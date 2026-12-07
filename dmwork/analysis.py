import json
import re
from collections import Counter
from html import escape

from .core import INFERENCE_GOALS, Analysis, digest, pack


def _audit_item(stage, reason, item, **extra):
    """Build a structured audit record for an excluded candidate evidence item."""
    record = {
        "stage": stage,
        "reason": reason,
        "message": item["message"],
        "quote": item["quote"],
        "kind": item["kind"],
        "period": item["period"],
        "strength": item["strength"],
        "observation": item["observation"],
    }
    record.update(extra)
    return record


def refine(store, audit=None):
    evidence, stats = {}, Counter()
    for job in store.db.execute("SELECT data,result FROM jobs WHERE phase='extract' ORDER BY rowid"):
        rows = json.loads(job["data"])
        for item in json.loads(job["result"])["items"]:
            stats["extracted"] += 1
            quote = item["quote"]
            matches = [r for r in rows if r["role"] == "target" and r["message"] == item["message"]
                       and quote.strip() and quote in r["text"]]
            if not matches or item["relevance"] != "업무":
                stats["excluded"] += 1
                if audit is not None:
                    reason = "원문 불일치 또는 대상 외 발언" if not matches else f"업무 관련성 제외 ({item['relevance']})"
                    audit.append(_audit_item("refine", reason, item, relevance=item["relevance"]))
                continue
            row = matches[0]
            offset = row["offset"] + row["text"].index(quote)
            key = (row["message"], offset, quote)
            contexts = [{"message": c["message"], "role": c["role"], "text": c["text"]}
                        for c in rows if c["message"] in item["context_messages"] and c["message"] != row["message"]]
            if quote != row["text"]:
                local = offset - row["offset"]
                nearby = row["text"][max(0, local-180):local+len(quote)+180]
                contexts.insert(0, dict(message=row["message"], role="target", text=nearby))
            if key in evidence:
                stats["duplicates"] += 1
                if audit is not None:
                    audit.append(_audit_item("refine", "동일 인용 중복", item,
                                             id=evidence[key]["id"], timestamp=row["timestamp"], offset=offset))
                for ctx in contexts:
                    if ctx not in evidence[key]["context"]:
                        evidence[key]["context"].append(ctx)
                continue
            evidence[key] = dict(id="E-" + digest(key)[:16], message=row["message"], timestamp=row["timestamp"],
                                 offset=offset, quote=quote, context=contexts,
                                 **{k: item[k] for k in ("kind", "period", "strength", "observation")})
    # Different overlapping chunks sometimes return a sentence and its substring.
    # Keep the longer verified span when both describe the same type of observation.
    kept = []
    spans = {}
    for item in sorted(evidence.values(), key=lambda x: -len(x["quote"])):
        group = spans.setdefault((item["message"], item["kind"], item["period"], item["strength"]), [])
        start = item["offset"]
        end = start + len(item["quote"])
        if any(a <= start and end <= b for a, b in group):
            stats["duplicates"] += 1
            if audit is not None:
                audit.append(_audit_item("refine", "상위 인용에 포함된 부분 중복", item,
                                         id=item["id"], timestamp=item["timestamp"], offset=item["offset"]))
            continue
        group.append((start, end))
        kept.append(item)
    return sorted(kept, key=lambda x: (x["timestamp"], x["message"], x["offset"])), dict(stats)


def insufficient():
    return Analysis(status="판단 불가", candidates=[], rejected=[], conflicts=[], hobby=[], questions=[],
                    limits=["직업군을 뒷받침할 검증된 업무 발언이 충분하지 않습니다."]).model_dump()


def checked_claims(claims, allowed, minimum=1):
    out = []
    for c in claims:
        ids = list(dict.fromkeys(c["evidence"]))
        if c["text"].strip() and len(ids) >= minimum and set(ids) <= allowed:
            out.append(dict(text=c["text"], evidence=ids))
    return out


def grounded(result, allowed):
    candidates, rejected = [], []
    for c in result["rejected"]:
        ids = list(dict.fromkeys(c["evidence"]))
        if c["family"].strip() and c["reason"].strip() and set(ids) <= allowed:
            rejected.append({**c, "evidence": ids})
    for c in result["candidates"]:
        support = checked_claims(c["support"], allowed)
        if not c["family"].strip():
            continue
        if not support:
            rejected.append(dict(family=c["family"], period=c["period"],
                                 reason="검증 가능한 지지 근거가 남지 않았습니다.", evidence=[]))
            continue
        candidates.append({**c, "support": support,
                           "against": checked_claims(c["against"], allowed)})
    return {**result, "status": result["status"] if candidates else "판단 불가",
            "candidates": candidates, "rejected": rejected,
            "conflicts": checked_claims(result["conflicts"], allowed, 2),
            "hobby": checked_claims(result["hobby"], allowed)}


def groups(items, enc, limit):
    group, used = [], 2
    for item in items:
        n = len(enc.encode_ordinary(pack(item))) + 1
        if n + 2 > limit:
            raise ValueError("근거 한 건이 종합 입력 한도를 넘었습니다. synthesis_tokens를 높이세요.")
        if group and used + n > limit:
            yield group
            group, used = [], 2
        group.append(item)
        used += n
    if group:
        yield group


def cited(analysis):
    claims = [*analysis["conflicts"], *analysis["hobby"]]
    for c in analysis["candidates"]:
        claims.extend(c["support"] + c["against"])
    return {i for claim in claims for i in claim["evidence"]}


def for_model(e):
    return {k: e[k] for k in ("id", "quote", "context", "strength", "period", "kind", "observation")} | {"date": e["timestamp"][:10]}


async def review(evidence, runner, audit=None):
    s = runner.s
    tasks = []
    with s.db:
        for group in groups(map(for_model, evidence), s.enc, s.cfg.synthesis_tokens):
            tasks.append((s.enqueue("review", group), {e["id"] for e in group}))
    if tasks:
        await runner.run("review")
    excluded, conflicts = set(), []
    for key, allowed in tasks:
        result = s.result(key)
        excluded.update(set(result["exclude"]) & allowed)
        conflicts.extend(checked_claims(result["conflicts"], allowed, 2))
    if audit is not None:
        for e in evidence:
            if e["id"] in excluded:
                audit.append(_audit_item("review", "문맥 검토 제외 (취미·농담·타인 경험·저관련성)", e,
                                         id=e["id"], timestamp=e["timestamp"], offset=e["offset"]))
    return ([e for e in evidence if e["id"] not in excluded],
            [c for c in conflicts if not excluded.intersection(c["evidence"])])


async def synthesize(evidence, runner, conflicts=(), goal="occupation"):
    s = runner.s
    if not evidence:
        return insufficient()
    lookup = {e["id"]: e for e in evidence}
    items = list(map(for_model, evidence))
    by_id = {item["id"]: item for item in items}
    for claim in conflicts:
        for eid in claim["evidence"]:
            by_id[eid].setdefault("review_conflicts", []).append(claim)
    depth = 0
    while True:
        tasks = []
        with s.db:
            for group in groups(items, s.enc, s.cfg.synthesis_tokens):
                allowed = {e["id"] for e in group} if depth == 0 else {k for e in group for k in e["sources"]}
                key = s.enqueue("synthesis", group)
                tasks.append((key, allowed))
        await runner.run("synthesis")
        results = [grounded(s.result(key), allowed) for key, allowed in tasks]
        if len(results) == 1:
            result = results[0]
            retained = []
            for c in result["candidates"]:
                ids = list(dict.fromkeys(i for claim in c["support"] for i in claim["evidence"]))
                supporting = [lookup[i] for i in ids]
                if goal == "occupation" and c["period"] == "현재":
                    supporting = [e for e in supporting if e["period"] != "과거"]
                    if not supporting:
                        result["rejected"].append(dict(family=c["family"], period=c["period"],
                            reason="과거 근거만으로 현재 직업군을 지지할 수 없습니다.", evidence=ids))
                        continue
                substantive = any(e["strength"] == "직접" or e["kind"] in
                                  {"담당 업무", "경험", "절차", "직무"} for e in supporting)
                # A weak candidate remains a hypothesis, not a confirmed occupation.
                if not substantive or (goal == "occupation" and c["period"] == "현재" and
                                      not any(e["period"] == "현재" for e in supporting)):
                    c = {**c, "confidence": "낮음"}
                retained.append(c)
            priority = {"높음": 0, "중간": 1, "낮음": 2}
            result["candidates"] = sorted(retained, key=lambda c: priority[c["confidence"]])
            if not retained or all(c["confidence"] == "낮음" for c in retained):
                result["status"] = "판단 불가"
            if depth:
                result["limits"].append("근거량이 많아 부분 분석을 종합했습니다. 압축 중 세부 맥락이 누락될 수 있습니다.")
            return result
        compact = []
        for result, (_, allowed) in zip(results, tasks):
            # Preserve EVERY verified ID and quote, not only IDs the model cited.
            # Context is omitted here to reduce the next synthesis input.
            sources = {i: {k: lookup[i][k] for k in
                            ("quote", "period", "kind", "strength", "observation")}
                       for i in sorted(allowed)}
            compact.append(dict(partial=result, sources=sources))
        if depth and len(compact) >= len(items):
            raise ValueError("부분 분석을 더 압축할 수 없습니다. synthesis_tokens를 높이세요.")
        items = compact
        depth += 1


def md(text):
    return re.sub(r"([\\\x60*_{}\[\]()#!|~>-])", r"\\\1", escape(text, quote=False)).replace("\n", "  \n")


def report(analysis, evidence, goal="occupation", custom_prompt=""):
    goal = goal or "occupation"
    custom = (custom_prompt or "").strip()
    is_occ = goal == "occupation" and not custom
    goal_title = "Discord 업무 발언 분석" if is_occ else f"Discord 대화 추론 분석 · {custom or INFERENCE_GOALS.get(goal, INFERENCE_GOALS['custom'])['label']}"
    lines = ["# " + goal_title, "", "**결론 · " + analysis["status"] + "**", "",
             f"검증된 근거 발언 {len(evidence)}건. 인용은 개인정보를 가린 대상자 원문이며, 메시지 번호는 내보내기 순번입니다.",
             "", "## " + ("직업군 후보 · 추정" if is_occ else "추론 후보 · 가설"), ""]

    def claims(title, entries):
        lines.extend(["", "### " + title, ""])
        lines.extend("- " + md(c["text"]) + " (" + ", ".join(c["evidence"]) + ")" for c in entries)
        if not entries:
            lines.append("확인된 항목 없음.")

    if not analysis["candidates"]:
        lines.append("결론을 제시하기에 근거가 부족합니다.")
    if analysis["status"] == "판단 불가" and analysis["candidates"]:
        lines.append("아래 항목은 검토할 잠정 가설이며, 결론을 단정한 것이 아닙니다.")
    for rank, c in enumerate(analysis["candidates"], 1):
        lines.extend(["", f"### {rank}. " + md(c["family"]) + " · " + c["period"] +
                      " · 신뢰도 " + c["confidence"]])
        claims("지지 근거", c["support"])
        claims("반대 근거", c["against"])
    lines.extend(["", "## " + ("제외된 직업군 가설" if is_occ else "배제된 대안 가설"), ""])
    for c in analysis["rejected"]:
        ids = ", ".join(c["evidence"]) or "해당 근거 없음"
        lines.append("- " + md(c["family"]) + " · " + c["period"] + ": " +
                     md(c["reason"]) + " (" + ids + ")")
    if not analysis["rejected"]:
        lines.append("기록된 항목 없음.")
    claims("상충하는 발언", analysis["conflicts"])
    claims("취미와 혼동할 가능성", analysis["hobby"])
    for title, values in [("추가 확인 사항", analysis["questions"]), ("분석의 한계", analysis["limits"])]:
        lines.extend(["", "## " + title, ""] + ["- " + md(v) for v in values or ["기록된 항목 없음."]])
    lines.extend(["", "## 확인한 사실 · 실제 발언", ""])
    for e in evidence:
        lines.extend([f"### {e['id']} · {e['timestamp']} · 메시지 {e['message']}", "",
                      "> " + md(e["quote"]).replace("\n", "\n> "), "",
                      f"해석 · {md(e['observation'])} ({e['strength']} 근거, {e['period']})", ""])
        for ctx in e["context"]:
            who = "대상" if ctx["role"] == "target" else "대화 상대"
            lines.append(f"- 문맥 · {who} #{ctx['message']} · " + md(ctx["text"]))
        lines.append("")
    return "\n".join(lines) + "\n"
