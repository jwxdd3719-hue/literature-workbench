"""Read-only task usage. No reservations or dispatch."""
import json

MODEL_PHASES = {"translation", "retry", "review"}


def usage_rows(db, task_id):
    return [dict(row) | {"binding": json.loads(row["binding_json"]), "ids": json.loads(row["scope_json"]),
                         "reasoning_parameters": json.loads(row["reasoning_parameters"] or "null")}
        for row in db.execute("""SELECT id,operation_id,phase,source,input_tokens,output_tokens,total_tokens,part,
                                     price_input,price_output,finish_reason,error_code,created_at,binding_json,scope_json,
                                     reasoning_tokens,reasoning_parameters,reserved_output
                                     FROM tex_usage WHERE task_id=? ORDER BY id""", (task_id,))]


def usage_summary(rows):
    tokens = ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens")
    groups = {phase: {source: {"requests": 0} | dict.fromkeys(tokens, 0) | {"cost": None}
                      for source in ("api", "estimate", "unknown")} for phase in sorted(MODEL_PHASES | {r["phase"] for r in rows})}
    for row in rows:
        group = groups[row["phase"]][row["source"]]
        group["requests"] += 1
        for key in tokens:
            value = row.get(key)
            group[key] = group[key] + value if None not in (group[key], value) else None
        if None in (row["input_tokens"], row["output_tokens"], row["price_input"], row["price_output"]):
            group["cost"] = None
        elif group["requests"] == 1 or group["cost"] is not None:
            group["cost"] = (group["cost"] or 0) + (
                row["input_tokens"] * row["price_input"] + row["output_tokens"] * row["price_output"]
            ) / 1_000_000
    return groups
