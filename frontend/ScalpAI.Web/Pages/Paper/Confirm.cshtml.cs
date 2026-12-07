using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Paper;

[Authorize(Policy = "PaperOperator")]
public sealed class ConfirmModel(PaperTradingApiClient paperApi) : PageModel
{
    [BindProperty(SupportsGet = true)]
    public Guid Id { get; set; }

    public PaperProposalResponse? Proposal { get; private set; }
    public string? Message { get; private set; }
    public bool CanApprove { get; private set; }

    public async Task<IActionResult> OnGetAsync()
    {
        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostApproveAsync()
    {
        var current = await paperApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (!current.IsSuccess)
        {
            Message = PaperPageSupport.Describe(current.Error!);
            return Page();
        }

        Proposal = current.Value;
        if (!PaperPageSupport.IsPending(Proposal))
        {
            Message = "The proposal is no longer pending. The backend state is shown below; no approval was sent.";
            return Page();
        }

        var result = await paperApi.ApproveProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Paper/Details", new { id = Id });
        }

        var error = result.Error!;
        Message = PaperPageSupport.Describe(error);
        if (error.IsUncertain)
        {
            var readback = await paperApi.GetProposalAsync(Id, HttpContext.RequestAborted);
            if (readback.IsSuccess)
            {
                Proposal = readback.Value!;
                Message = Proposal.Status == PaperProposalStatuses.Pending
                    ? "The approval response was uncertain. The proposal is still pending; no automatic retry was made. You may explicitly retry this same approval."
                    : "The approval response was uncertain. The current backend state is shown below; no automatic retry was made.";
            }
            else
            {
                Message = "The approval response was uncertain and the current state could not be read. Check the same proposal before deciding whether to retry.";
            }
        }

        CanApprove = !PaperPageSupport.IsPaused(error) && PaperPageSupport.IsPending(Proposal);
        return Page();
    }

    private async Task LoadAsync()
    {
        var result = await paperApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            Proposal = result.Value;
            CanApprove = PaperPageSupport.IsPending(Proposal);
        }
        else
        {
            Response.StatusCode = result.Error!.StatusCode ?? StatusCodes.Status502BadGateway;
            Message = PaperPageSupport.Describe(result.Error);
        }
    }
}
