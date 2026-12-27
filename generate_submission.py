"""Create the canonical compositions from the generated deterministic dataset."""
import json
from pathlib import Path

from bot import compose

ROOT = Path(__file__).parent
DATA = ROOT / "expanded"


def load(folder: str, key: str) -> dict:
    values = {}
    for path in (DATA / folder).glob("*.json"):
        item = json.loads(path.read_text(encoding="utf-8"))
        values[item[key]] = item
    return values


def main() -> None:
    categories = load("categories", "slug")
    merchants = load("merchants", "merchant_id")
    customers = load("customers", "customer_id")
    triggers = load("triggers", "id")
    pairs = json.loads((DATA / "test_pairs.json").read_text(encoding="utf-8"))["pairs"]
    output = []
    sendable = 0
    for pair in pairs:
        trigger = triggers[pair["trigger_id"]]
        merchant = merchants[pair["merchant_id"]]
        customer = customers.get(pair.get("customer_id"))
        result = compose(categories[merchant["category_slug"]], merchant, trigger, customer)
        sendable += int(bool(result.get("send")))
        # Match the documented JSONL message schema exactly. An empty body plus
        # cta=none is an explicit non-send for a placeholder/unconsented pair;
        # never manufacture a customer message just to fill the canonical set.
        record = {"test_id": pair["test_id"], "body": result.get("body", ""),
                  "cta": result.get("cta", "none"), "send_as": result.get("send_as", "vera"),
                  "suppression_key": result.get("suppression_key", ""),
                  "rationale": result.get("rationale") or ("Suppressed: " + result.get("reason", "insufficient context"))}
        output.append(record)
    (ROOT / "submission.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in output), encoding="utf-8")
    print(f"Wrote {len(output)} compositions to submission.jsonl ({sendable} sendable; suppressed rows have empty bodies)")


if __name__ == "__main__":
    main()
