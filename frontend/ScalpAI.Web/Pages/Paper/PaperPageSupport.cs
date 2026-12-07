using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Paper;

internal static class PaperPageSupport
{
    public static string Describe(PaperApiError error)
    {
        if (IsPaused(error))
        {
            return "Paper trading is paused by the operator; nothing was created or approved";
        }

        if (error.Kind == PaperApiErrorKind.Unprocessable &&
            error.Code == "creation_rejected" &&
            error.Reasons is { Count: > 0 })
        {
            return "The backend rejected proposal creation.";
        }

        return error.Describe();
    }

    public static bool IsRetryable(PaperApiError error) =>
        error.Kind is not (PaperApiErrorKind.Conflict or PaperApiErrorKind.Unprocessable);

    public static bool IsPaused(PaperApiError error) =>
        error.Kind == PaperApiErrorKind.Conflict && error.Code == "paper_trading_paused";

    public static bool IsPending(PaperProposalResponse? proposal) =>
        proposal?.Status == PaperProposalStatuses.Pending;
}
