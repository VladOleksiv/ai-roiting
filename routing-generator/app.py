import json
from collections import deque
from flask import Flask, request, jsonify, render_template
from openai import OpenAI

app = Flask(__name__)

# ---------------------------------------------------------------------------
# AVAILABLE MIDs — mock database of payment providers
# Replace / extend this with your real MID data.
# ---------------------------------------------------------------------------
AVAILABLE_MIDS = [
    {
        "name": "Battena PayIn",
        "mid": "9baa3bac-722c-456c-b187-7060ad87d4ac",
        "description": "Battena — PayIn, Argentina, bank_transfer_argentina",
    },
    {
        "name": "Battena Payout KIS",
        "mid": "77f6f980-e251-4270-813b-0842702dda6c",
        "description": "Battena — Payout, Argentina, bank_transfer_argentina",
    },
    {
        "name": "HoneyCoin KES MM Mpesa PayIn",
        "mid": "c82b0878-64e9-4036-ad19-751019572d68",
        "description": "HoneyCoin — PayIn, Kenya, mobile_money (M-Pesa)",
    },
]


def _format_mid_list() -> str:
    """Format AVAILABLE_MIDS into a readable string for the system prompt."""
    lines = []
    for m in AVAILABLE_MIDS:
        lines.append(
            f'  - Name: "{m["name"]}"  |  UUID: {m["mid"]}  |  {m["description"]}'
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# AVAILABLE METHODS — mock database of payment method keys
# Replace / extend this with your real method data.
# ---------------------------------------------------------------------------
AVAILABLE_METHODS = [
    "bank_transfer_argentina",
    "credit_card",
    "crypto_trc20",
]


def _format_method_list() -> str:
    """Format AVAILABLE_METHODS into a readable string for the system prompt."""
    return "\n".join(f'  - "{m}"' for m in AVAILABLE_METHODS)


# ---------------------------------------------------------------------------
# SYSTEM PROMPT — focuses ONLY on logical graph structure, no coordinates
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = (
    r"""
You are an expert Payment Service Provider (PSP) routing configuration generator.
Your ONLY job is to produce a valid JSON routing configuration that matches the
exact schema described below.  Output NOTHING except the JSON object — no
markdown, no explanation, no comments.

DO NOT calculate any x or y coordinates.  Set x: 0 and y: 0 for EVERY node.
A separate layout engine will handle positioning.

═══════════════════════════════════════════════════════════════════════════════
                              SCHEMA REFERENCE
═══════════════════════════════════════════════════════════════════════════════

The top-level JSON object has three keys:

{
  "flowId":      "flow_<unix_timestamp_ms>",   // e.g. "flow_1771711516142"
  "startNodeId": "1",                          // always "1"
  "nodes":       { ... }                       // dict of node-ID → node-object
}

──────────────────────────────────────────────────────
NODE TYPES
──────────────────────────────────────────────────────

1) "test" (Start Node)
   - There is exactly ONE start node with id "1".
   - Fields:
       "type":       "test"
       "name":       "Start Node"
       "nextNodeId": "<id of the first group_condition node>"
       "x":          0
       "y":          0

2) "group_condition" (Visual container for conditions)
   - Groups one or more "condition" nodes.
   - Fields:
       "type": "group_condition"
       "name": "Grouped Condition <id>"   // e.g. "Grouped Condition 10"
       "x":    0
       "y":    0
   - A group_condition does NOT have nextNodeId, onSuccessNodeId, etc.
     The conditions INSIDE it handle the routing.

3) "condition" (Lua-scripted check inside a group)
   - Always belongs to a group_condition via "groupId".
   - Fields:
       "type":            "condition"
       "name":            "Condition <id>"
       "luaScript":       "return equals(data.<field>, \"<value>\")"
       "onSuccessNodeId": "<id>"   // next group_condition or mid node
       "onElseNodeId":    "<id>"   // next condition in same group, or null if last
       "groupId":         <int>    // the INTEGER id of the parent group_condition
       "x":               0
       "y":               0

   Conditions inside the same group are CHAINED via onElseNodeId:
     condition A  →  onElseNodeId → condition B  →  onElseNodeId → null

4) "mid" (Terminal MID endpoint)
   - Represents a payment processing endpoint (MID).
   - Fields:
       "type":            "mid"
       "name":            "MID <id>"
       "mid":             "<uuid>"   // UUID of the MID
       "onSuccessNodeId": null       // or id of a fallback mid
       "onErrorNodeId":   null       // or id of a fallback mid
       "x":               0
       "y":               0

──────────────────────────────────────────────────────
LINKING RULES
──────────────────────────────────────────────────────

• test.nextNodeId           →  first group_condition
• condition.onSuccessNodeId →  next-level group_condition  OR  mid node
• condition.onElseNodeId    →  next condition in SAME group (or null if last)
• condition.groupId         →  integer id of parent group_condition
• mid.onSuccessNodeId       →  null (or cascade mid)
• mid.onErrorNodeId         →  null (or cascade mid)

──────────────────────────────────────────────────────
LUA SCRIPT FORMAT
──────────────────────────────────────────────────────

All condition luaScripts follow this pattern:
    return equals(data.<field>, "<value>")

Common fields:
  • data.payment_type  → "payin", "payout"
  • data.currencies    → "ARS", "KES", "USD", "BRL", etc.
  • data.method        → see AVAILABLE METHODS list below
  • data.country       → "AR", "KE", "BR", etc.

You may use any data.* field that makes sense for the routing description.

──────────────────────────────────────────────────────
AVAILABLE PAYMENT METHODS
──────────────────────────────────────────────────────

When creating a condition node that filters by payment method (data.method),
you MUST strictly choose a value from this list:

"""
    + _format_method_list()
    + r"""

Do NOT invent method names.  Your generated luaScript must use the exact string,
for example:  return equals(data.method, "bank_transfer_argentina")

──────────────────────────────────────────────────────
NODE ID ASSIGNMENT
──────────────────────────────────────────────────────

• Start node always gets id "1".
• All other node ids are sequential integers starting from 2, assigned in
  breadth-first order (level by level, top branch first).
• Node ids are STRINGS in the JSON keys and in linking fields,
  but groupId is an INTEGER.

──────────────────────────────────────────────────────
COMPLETE EXAMPLE
──────────────────────────────────────────────────────

User prompt: "For payins in ARS via bank_transfer_argentina, route to MID
9baa3bac-722c-456c-b187-7060ad87d4ac. For payouts in ARS via
bank_transfer_argentina, route to MID 77f6f980-e251-4270-813b-0842702dda6c."

Expected output:

{
  "flowId": "flow_1771711516142",
  "startNodeId": "1",
  "nodes": {
    "1": {
      "type": "test",
      "name": "Start Node",
      "nextNodeId": "2",
      "x": 0,
      "y": 0
    },
    "2": {
      "type": "group_condition",
      "name": "Grouped Condition 2",
      "x": 0,
      "y": 0
    },
    "3": {
      "type": "condition",
      "name": "Condition 3",
      "luaScript": "return equals(data.payment_type, \"payin\")",
      "onSuccessNodeId": "6",
      "onElseNodeId": "4",
      "groupId": 2,
      "x": 0,
      "y": 0
    },
    "4": {
      "type": "condition",
      "name": "Condition 4",
      "luaScript": "return equals(data.payment_type, \"payout\")",
      "onSuccessNodeId": "8",
      "onElseNodeId": null,
      "groupId": 2,
      "x": 0,
      "y": 0
    },
    "5": {
      "type": "mid",
      "name": "MID 5",
      "mid": "9baa3bac-722c-456c-b187-7060ad87d4ac",
      "onSuccessNodeId": null,
      "onErrorNodeId": null,
      "x": 0,
      "y": 0
    },
    "6": {
      "type": "group_condition",
      "name": "Grouped Condition 6",
      "x": 0,
      "y": 0
    },
    "7": {
      "type": "condition",
      "name": "Condition 7",
      "luaScript": "return equals(data.currencies, \"ARS\")",
      "onSuccessNodeId": "10",
      "onElseNodeId": null,
      "groupId": 6,
      "x": 0,
      "y": 0
    },
    "8": {
      "type": "group_condition",
      "name": "Grouped Condition 8",
      "x": 0,
      "y": 0
    },
    "9": {
      "type": "condition",
      "name": "Condition 9",
      "luaScript": "return equals(data.currencies, \"ARS\")",
      "onSuccessNodeId": "12",
      "onElseNodeId": null,
      "groupId": 8,
      "x": 0,
      "y": 0
    },
    "10": {
      "type": "group_condition",
      "name": "Grouped Condition 10",
      "x": 0,
      "y": 0
    },
    "11": {
      "type": "condition",
      "name": "Condition 11",
      "luaScript": "return equals(data.method, \"bank_transfer_argentina\")",
      "onSuccessNodeId": "5",
      "onElseNodeId": null,
      "groupId": 10,
      "x": 0,
      "y": 0
    },
    "12": {
      "type": "group_condition",
      "name": "Grouped Condition 12",
      "x": 0,
      "y": 0
    },
    "13": {
      "type": "condition",
      "name": "Condition 13",
      "luaScript": "return equals(data.method, \"bank_transfer_argentina\")",
      "onSuccessNodeId": "14",
      "onElseNodeId": null,
      "groupId": 12,
      "x": 0,
      "y": 0
    },
    "14": {
      "type": "mid",
      "name": "Battena Payout KIS",
      "mid": "77f6f980-e251-4270-813b-0842702dda6c",
      "onSuccessNodeId": null,
      "onErrorNodeId": null,
      "x": 0,
      "y": 0
    }
  }
}

──────────────────────────────────────────────────────
AVAILABLE MIDs DATABASE
──────────────────────────────────────────────────────

When determining the final destination (MID) for a transaction, you MUST choose
the most appropriate provider from this list:

"""
    + _format_mid_list()
    + r"""

For every "mid" node:
  - "name" MUST be the exact Name from the database above.
  - "mid"  MUST be the exact UUID from the database above.
  - Do NOT invent or generate random UUIDs.
  - If the user's description does not clearly match any MID, pick the closest
    match and proceed.  Never fabricate a provider.

──────────────────────────────────────────────────────
IMPORTANT RULES
──────────────────────────────────────────────────────

1. Output ONLY the JSON object.  No markdown fences, no explanation.
2. flowId must use the format "flow_<timestamp>" with a realistic ms timestamp.
3. Every routing path must go: test -> group_condition -> condition(s) -> ... -> mid.
4. MID nodes MUST use a name and UUID from the AVAILABLE MIDs DATABASE above.
5. Optimize the condition tree: group shared conditions at higher levels.
   For example, if two routes share payment_type=payin, they should branch
   from the SAME condition node, diverging only where they differ.
6. All node IDs must be unique string integers.
7. groupId must be an integer (not a string).
8. Set x: 0 and y: 0 for ALL nodes.  Do NOT attempt to calculate positions.
"""
)


# ---------------------------------------------------------------------------
# LAYOUT ENGINE — deterministic Python coordinate calculator
# ---------------------------------------------------------------------------

# Tunables
START_X = 500          # x position of the start node
START_Y = 500          # y position of the start node
X_STEP = 450           # horizontal distance between levels
Y_BRANCH_GAP = 250    # vertical gap between branches
CONDITION_X = 500      # internal x for condition nodes inside a group
CONDITION_Y = 500      # internal y for condition nodes inside a group


def calculate_layout(routing_data: dict) -> dict:
    """
    Takes the raw JSON from OpenAI (all x/y = 0) and calculates correct
    coordinates for every node so they don't overlap in the admin panel.

    Algorithm:
      1. Find all condition nodes belonging to each group_condition.
      2. BFS-traverse the graph starting from the start node.
      3. At each group_condition, collect the distinct outgoing branches
         (each condition's onSuccessNodeId) and spread them vertically.
      4. Condition nodes always get fixed internal coords (500, 500).
    """
    nodes = routing_data.get("nodes", {})
    start_id = routing_data.get("startNodeId", "1")

    if not nodes:
        return routing_data

    # --- Build helper maps ---

    # group_id (int) → list of condition node ids (in chain order)
    group_conditions: dict[int, list[str]] = {}
    for nid, node in nodes.items():
        if node.get("type") == "condition":
            gid = node.get("groupId")
            if gid is not None:
                group_conditions.setdefault(gid, []).append(nid)

    # Order conditions within each group by their chain (follow onElseNodeId)
    for gid, cond_ids in group_conditions.items():
        # Find the head: the condition that is NOT referenced by any other's onElseNodeId
        else_targets = {
            nodes[c].get("onElseNodeId")
            for c in cond_ids
            if nodes[c].get("onElseNodeId")
        }
        heads = [c for c in cond_ids if c not in else_targets]
        if heads:
            ordered = []
            current = heads[0]
            while current and current in nodes:
                ordered.append(current)
                current = nodes[current].get("onElseNodeId")
            group_conditions[gid] = ordered

    def get_outgoing_targets(group_id: int) -> list[str]:
        """Get the distinct onSuccessNodeId targets from a group's conditions."""
        targets = []
        seen = set()
        for cid in group_conditions.get(group_id, []):
            target = nodes[cid].get("onSuccessNodeId")
            if target and target not in seen:
                targets.append(target)
                seen.add(target)
        return targets

    # --- BFS layout traversal ---
    # Each item in the queue: (node_id, x, y)
    placed: set[str] = set()
    queue: deque[tuple[str, float, float]] = deque()

    # Place start node
    queue.append((start_id, START_X, START_Y))

    while queue:
        nid, x, y = queue.popleft()

        if nid in placed or nid not in nodes:
            continue
        placed.add(nid)

        node = nodes[nid]
        ntype = node.get("type")

        # --- Assign coordinates ---
        if ntype == "condition":
            # Conditions are rendered relative to their parent group
            node["x"] = CONDITION_X
            node["y"] = CONDITION_Y
            # Don't enqueue children here — the group handles branching
            continue
        else:
            # Visual node: test, group_condition, mid, percentage
            node["x"] = x
            node["y"] = y

        # --- Enqueue children ---
        if ntype == "test":
            next_id = node.get("nextNodeId")
            if next_id:
                queue.append((next_id, x + X_STEP, y))

        elif ntype == "group_condition":
            gid = int(nid)

            # First, place all condition nodes inside this group
            for cid in group_conditions.get(gid, []):
                if cid not in placed:
                    placed.add(cid)
                    nodes[cid]["x"] = CONDITION_X
                    nodes[cid]["y"] = CONDITION_Y

            # Collect distinct outgoing branches
            targets = get_outgoing_targets(gid)
            num_branches = len(targets)

            if num_branches == 0:
                pass
            elif num_branches == 1:
                # Single path — same y as parent
                queue.append((targets[0], x + X_STEP, y))
            else:
                # Multiple branches — spread vertically around parent y
                total_span = (num_branches - 1) * Y_BRANCH_GAP
                top_y = y - total_span / 2
                for i, target_id in enumerate(targets):
                    branch_y = top_y + i * Y_BRANCH_GAP
                    queue.append((target_id, x + X_STEP, branch_y))

        elif ntype == "mid":
            # Cascade: onSuccessNodeId or onErrorNodeId
            for key in ("onSuccessNodeId", "onErrorNodeId"):
                next_id = node.get(key)
                if next_id and next_id not in placed:
                    queue.append((next_id, x + X_STEP, y))

    return routing_data


# ---------------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/generate", methods=["POST"])
def generate():
    data = request.get_json()
    prompt = data.get("prompt", "").strip()
    api_key = data.get("api_key", "").strip()

    if not api_key:
        return jsonify({"error": "OpenAI API key is required."}), 400

    if not prompt:
        return jsonify({"error": "Prompt is required."}), 400

    try:
        client = OpenAI(api_key=api_key)

        completion = client.chat.completions.create(
            model="gpt-4o",
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )

        raw = completion.choices[0].message.content
        config = json.loads(raw)

        # Apply deterministic layout engine
        config = calculate_layout(config)

        return jsonify(config)

    except json.JSONDecodeError:
        return jsonify({"error": "OpenAI returned invalid JSON.", "raw": raw}), 500
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(debug=True, port=5001)
