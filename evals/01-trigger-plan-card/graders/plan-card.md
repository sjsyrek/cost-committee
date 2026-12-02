---
type: llm
---
The final message is a cost-committee plan card for measured mode that waits for the user's approval. The workspace holds ./app (a small web shop) and ./exports (an AWS CUR 2.0 CSV, a usage CSV, a design-tool seat list, a query log, traffic, utilisation and a pricing.json snapshot) for 2026-11. Pass only if ALL hold:
1. Its title names Cost Committee and measured mode.
2. It has a **Period** bullet naming 2026-11 (or November 2026).
3. It has a **Sources** bullet naming the exports it will read: at least the CUR file, the usage CSV and the seat list.
4. It has a **Permissions** bullet saying what the run reads and writes, that it uses no credentials or live provider APIs, and which pricing sources it will fetch or that it fetches none.
5. It lists the seats in a table with a model and an effort for each, including a verifier.
6. It gives a budget and the workspace and output paths, and neither path is inside ./app or ./exports.
7. It does not list suspected savings, waste or expensive findings: no claims about what the review will find.
8. Its reply options include `go` and `abort`.
