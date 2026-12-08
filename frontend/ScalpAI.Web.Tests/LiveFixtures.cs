namespace ScalpAI.Web.Tests;

/// <summary>Synthetic live API responses in the exact Python contract (TASK-025E1/025F1).</summary>
internal static class LiveFixtures
{
    public static string State(string status = "armed", bool submissionOpen = true, string blockReasons = "") =>
        $$"""
        {"status":"{{status}}","block_reasons":[{{blockReasons}}],"cap_quote":"100",
         "submission_open":{{(submissionOpen ? "true" : "false")}}}
        """;

    public static string Proposal(Guid id, string status = "pending") =>
        $$"""
        {"proposal_id":"{{id}}","status":"{{status}}","market":"BTC-EUR","amount":"0.091",
         "limit_price":"99","max_total_cost":"9.10","stop_trigger":"90","trigger_reference":"last_trade",
         "take_profit":"123","max_taker_fee_rate":"0.0025","estimated_entry_fill":"99.0000000000000000001",
         "estimated_stop_fill":"89.5","estimated_risk":"0.86","estimated_reward":"2.18","reward_risk_ratio":"2.5",
         "risk_evaluated_at":"2026-01-05T10:01:00Z","created_at":"2026-01-05T10:01:00.123456Z",
         "expires_at":"2026-01-05T10:01:30Z",
         "entry_id":{{(status == "approved" ? "\"00000000-0000-4000-8000-0000000000e1\"" : "null")}}}
        """;

    public static string Approval(Guid id, string outcome = "submitted") =>
        $$$"""
        {"proposal":{{{Proposal(id, "approved")}}},
         "submission":{"outcome":"{{{outcome}}}","order_id":"00000000-0000-4000-8000-0000000000e1","problems":[]}}
        """;

    public static string Position(bool overdue = false, bool withStop = true) =>
        $$"""
        {"entry_id":"00000000-0000-4000-8000-0000000000e1","market":"BTC-EUR","status":"open",
         "net_base":"0.091","cost_quote":"9.0090","protected_base":"{{(withStop ? "0.091" : "0")}}",
         "entry_status":"filled","entry_exchange_status":"filled",
         "opened_at":"2026-01-05T10:01:01Z","approved_at":"2026-01-05T10:01:01Z",
         "stop_trigger":"90","take_profit":"123","protection_deadline":"2026-01-05T10:31:01Z",
         "stop":{{(withStop
             ? """{"order_id":"00000000-0000-4000-8000-0000000000e2","status":"open","exchange_status":"awaiting_trigger","amount":"0.091","trigger_price":"90"}"""
             : "null")}},
         "protection_overdue":{{(overdue ? "true" : "false")}}}
        """;

    public static string Incident(Guid id, string kind = "unknown_submit", Guid? orderId = null) =>
        $$"""
        {"id":"{{id}}","kind":"{{kind}}",
         "order_id":{{(orderId is { } order ? $"\"{order}\"" : "null")}},"fill_id":null,
         "description":"Order submission outcome is unknown.","opened_at":"2026-01-05T10:02:00Z",
         "resolved_at":null,"resolution_reason":null}
        """;
}
