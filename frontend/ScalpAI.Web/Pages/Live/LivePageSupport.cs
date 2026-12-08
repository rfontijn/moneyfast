using System.Globalization;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Live;

internal static class LivePageSupport
{
    public static string Describe(LiveApiError error)
    {
        if (error.IsUncertain)
        {
            return "The outcome is unknown. Nothing was retried. Check the live state, positions and incidents " +
                   "before doing anything else.";
        }

        return (error.Kind, error.Code) switch
        {
            (LiveApiErrorKind.Conflict, "live_submission_closed") =>
                "Live order submission is closed in code. No order was sent.",
            (LiveApiErrorKind.Conflict, "proposal_not_pending") => "The proposal is no longer pending. No order was sent.",
            (LiveApiErrorKind.Conflict, "proposal_expired") => "The proposal has expired. No order was sent.",
            (LiveApiErrorKind.Conflict, "market_not_enabled") => "This market is not enabled for live trading.",
            (LiveApiErrorKind.Conflict, "proposal_conflict") =>
                "This proposal ID or signal already belongs to another live proposal.",
            (LiveApiErrorKind.Conflict, "live_refused") =>
                "The live ledger refused the command (for example: not armed, blocked, cap reached, " +
                "or not allowed in the current state). Nothing was changed.",
            (LiveApiErrorKind.Conflict, _) => "The backend refused the command because of a conflict.",
            (LiveApiErrorKind.Unprocessable, "creation_rejected") => "The backend rejected proposal creation.",
            (LiveApiErrorKind.Unprocessable, _) => "The backend could not accept this request (422).",
            (LiveApiErrorKind.NotFound, _) => "The live record or stored signal was not found (404).",
            (LiveApiErrorKind.Unavailable, _) =>
                "Trustworthy market inputs are temporarily unavailable (503). Nothing was decided.",
            (LiveApiErrorKind.Unauthorized, _) => "The live service rejected its server credential (401).",
            (LiveApiErrorKind.Timeout, _) => "The live service timed out.",
            (LiveApiErrorKind.ConnectionFailed, _) => "Could not connect to the live service.",
            (LiveApiErrorKind.InvalidResponse, _) => "The live service returned an invalid response.",
            _ => $"The live service returned HTTP {error.StatusCode?.ToString(CultureInfo.InvariantCulture) ?? "?"}.",
        };
    }

    public static string DescribeOutcome(string outcome) => outcome switch
    {
        LiveSubmissionOutcomes.Submitted =>
            "The FOK entry was submitted. The worker confirms the fill and then places the single protective stop.",
        LiveSubmissionOutcomes.Rejected => "Bitvavo rejected the entry. Nothing is open.",
        LiveSubmissionOutcomes.Unknown =>
            "The submission outcome is UNKNOWN. An incident was opened and live trading is blocked. " +
            "Check Bitvavo order history and balance before releasing the order.",
        LiveSubmissionOutcomes.NotReady => "Not ready; nothing was sent.",
        LiveSubmissionOutcomes.NotProtectable => "Not protectable; nothing was sent.",
        _ => "Unknown outcome.",
    };

    public static string Utc(DateTimeOffset? value) =>
        value?.UtcDateTime.ToString("yyyy-MM-dd HH:mm:ss 'UTC'", CultureInfo.InvariantCulture) ?? "—";
}
