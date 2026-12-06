using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Paper;

[Authorize(Policy = "PaperOperator")]
public sealed class DetailsModel(PaperTradingApiClient paperApi) : PageModel
{
    [BindProperty(SupportsGet = true)]
    public Guid Id { get; set; }

    public PaperProposalResponse? Proposal { get; private set; }
    public string? Message { get; private set; }

    public async Task<IActionResult> OnGetAsync() => await LoadAsync();

    public async Task<IActionResult> OnPostCancelAsync()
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
            Message = "The proposal is no longer pending. The backend state is shown below; no cancellation was sent.";
            return Page();
        }

        var result = await paperApi.CancelProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Paper/Details", new { id = Id });
        }

        Message = PaperPageSupport.Describe(result.Error!);
        if (result.Error!.IsUncertain)
        {
            var readback = await paperApi.GetProposalAsync(Id, HttpContext.RequestAborted);
            if (readback.IsSuccess)
            {
                Proposal = readback.Value;
                Message = "The cancellation response was uncertain. The current backend state is shown below; no automatic retry was made.";
            }
            else
            {
                Message = "The cancellation response was uncertain and the current state could not be read. Use Refresh to check the same proposal before deciding whether to retry.";
            }

            return Page();
        }

        // Keep the latest state for a deliberate user retry; the next POST re-reads it.
        return Page();
    }

    private async Task<IActionResult> LoadAsync()
    {
        var result = await paperApi.GetProposalAsync(Id, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            Proposal = result.Value;
        }
        else
        {
            Response.StatusCode = result.Error!.StatusCode ?? StatusCodes.Status502BadGateway;
            Message = PaperPageSupport.Describe(result.Error);
        }

        return Page();
    }
}
