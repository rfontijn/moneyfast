using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Live;

/// <summary>
/// The explicit, per-trade live approval. Viewing never mutates; only the deliberate POST approves,
/// and an uncertain outcome is never retried from this page.
/// </summary>
[Authorize(Policy = "PaperOperator")]
public sealed class ConfirmModel(LiveTradingApiClient liveApi) : PageModel
{
    [BindProperty(SupportsGet = true)]
    public Guid Id { get; set; }

    public LiveProposalResponse? Proposal { get; private set; }
    public LiveStateResponse? State { get; private set; }
    public string? Message { get; private set; }
    public bool ApprovalUncertain { get; private set; }

    // Fail closed: approval is offered only with a readable, armed state and an open submission gate.
    public bool CanApprove =>
        !ApprovalUncertain &&
        Proposal?.IsPending == true &&
        State is { SubmissionOpen: true, Status: LiveTradingStatuses.Armed };

    public async Task<IActionResult> OnGetAsync()
    {
        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostApproveAsync()
    {
        await LoadAsync();
        if (Proposal is null)
        {
            return Page();
        }

        if (!CanApprove)
        {
            Message = "Approval is not possible now: the proposal must be pending and unexpired, live trading armed " +
                      "and order submission open. No approval was sent.";
            return Page();
        }

        var result = await liveApi.ApproveProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Live/Details", new { id = Id, outcome = result.Value!.Submission.Outcome });
        }

        var error = result.Error!;
        Message = LivePageSupport.Describe(error);
        if (error.IsUncertain)
        {
            ApprovalUncertain = true;
            var readback = await liveApi.GetProposalAsync(Id, HttpContext.RequestAborted);
            Proposal = readback.Value ?? Proposal;
            Message = "The approval outcome is unknown. Nothing was retried. Check the live operator page for " +
                      "positions and incidents before doing anything else.";
        }

        return Page();
    }

    private async Task LoadAsync()
    {
        var proposal = await liveApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (!proposal.IsSuccess)
        {
            Response.StatusCode = proposal.Error!.StatusCode ?? StatusCodes.Status502BadGateway;
            Message = LivePageSupport.Describe(proposal.Error);
            return;
        }

        Proposal = proposal.Value;
        var state = await liveApi.GetStateAsync(HttpContext.RequestAborted);
        State = state.Value;
        if (state.Error is { } error)
        {
            Message = "The live state could not be read, so approval is not offered: " + LivePageSupport.Describe(error);
        }
    }
}
