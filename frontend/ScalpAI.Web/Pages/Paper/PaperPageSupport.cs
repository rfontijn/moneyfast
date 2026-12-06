using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Paper;

internal static class PaperPageSupport
{
    public static string Describe(PaperApiError error)
    {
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

    public static bool IsPending(PaperProposalResponse? proposal) =>
        proposal?.Status == PaperProposalStatuses.Pending;
}
