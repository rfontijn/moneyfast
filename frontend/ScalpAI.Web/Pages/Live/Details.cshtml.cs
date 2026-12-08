using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Live;

[Authorize(Policy = "PaperOperator")]
public sealed class DetailsModel(LiveTradingApiClient liveApi) : PageModel
{
    [BindProperty(SupportsGet = true)]
    public Guid Id { get; set; }

    // The approval outcome after the redirect from the confirmation page; only known values are shown.
    [BindProperty(SupportsGet = true, Name = "outcome")]
    public string? Outcome { get; set; }

    public LiveProposalResponse? Proposal { get; private set; }
    public string? Message { get; private set; }

    public string? OutcomeMessage =>
        Outcome is not null && LiveSubmissionOutcomes.All.Contains(Outcome, StringComparer.Ordinal)
            ? LivePageSupport.DescribeOutcome(Outcome)
            : null;

    // The backend still stores an expired proposal as pending, so it can be cancelled too.
    public bool CanCancel =>
        Proposal?.Status is LiveProposalStatuses.Pending or LiveProposalStatuses.Expired;

    public async Task<IActionResult> OnGetAsync()
    {
        var result = await liveApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            Proposal = result.Value;
        }
        else
        {
            Response.StatusCode = result.Error!.StatusCode ?? StatusCodes.Status502BadGateway;
            Message = LivePageSupport.Describe(result.Error);
        }

        return Page();
    }

    public async Task<IActionResult> OnPostCancelAsync()
    {
        Outcome = null;
        var current = await liveApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (!current.IsSuccess)
        {
            Message = LivePageSupport.Describe(current.Error!);
            return Page();
        }

        Proposal = current.Value;
        if (!CanCancel)
        {
            Message = "The proposal is no longer pending. The backend state is shown below; no cancellation was sent.";
            return Page();
        }

        var result = await liveApi.CancelProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Live/Details", new { id = Id });
        }

        Message = LivePageSupport.Describe(result.Error!);
        if (result.Error!.IsUncertain)
        {
            var readback = await liveApi.GetProposalAsync(Id, HttpContext.RequestAborted);
            Proposal = readback.Value;
            Message = readback.IsSuccess
                ? "The cancellation response was uncertain. The current backend state is shown below; no automatic retry was made."
                : "The cancellation response was uncertain and the current state could not be read. Refresh before deciding whether to retry.";
        }

        return Page();
    }
}
