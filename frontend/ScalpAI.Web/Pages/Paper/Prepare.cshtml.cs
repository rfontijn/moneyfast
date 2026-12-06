using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Paper;

[Authorize(Policy = "PaperOperator")]
public sealed class PrepareModel(
    BackendApiClient backend,
    PaperTradingApiClient paperApi) : PageModel
{
    [BindProperty(SupportsGet = true, Name = "proposal_id")]
    public Guid? ProposalId { get; set; }

    [BindProperty(SupportsGet = true, Name = "instrument_id")]
    public Guid InstrumentId { get; set; }

    [BindProperty(SupportsGet = true, Name = "source")]
    public string Source { get; set; } = string.Empty;

    [BindProperty(SupportsGet = true, Name = "timeframe")]
    public string Timeframe { get; set; } = string.Empty;

    [BindProperty(SupportsGet = true, Name = "candle_open_time")]
    public string CandleOpenTime { get; set; } = string.Empty;

    [BindProperty(SupportsGet = true, Name = "strategy_id")]
    public string StrategyId { get; set; } = string.Empty;

    [BindProperty(SupportsGet = true, Name = "strategy_version")]
    public string StrategyVersion { get; set; } = string.Empty;

    public string? Message { get; private set; }
    public IReadOnlyList<string> RejectionReasons { get; private set; } = [];
    public bool CanSubmit { get; private set; }

    private PaperSignalKey SignalKey => new(
        InstrumentId, Source, Timeframe, CandleOpenTime, StrategyId, StrategyVersion);

    public async Task<IActionResult> OnGetAsync()
    {
        if (!SignalKey.IsValid())
        {
            Message = "The signal key is missing or invalid. Return to Signals and select a current LONG signal.";
            return Page();
        }

        if (ProposalId is null || ProposalId == Guid.Empty)
        {
            return RedirectToPage("/Paper/Prepare", new
            {
                proposal_id = Guid.NewGuid(),
                instrument_id = InstrumentId,
                source = Source,
                timeframe = Timeframe,
                candle_open_time = CandleOpenTime,
                strategy_id = StrategyId,
                strategy_version = StrategyVersion,
            });
        }

        var existing = await paperApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
        if (existing.IsSuccess)
        {
            return RedirectToPage("/Paper/Details", new { id = ProposalId.Value });
        }

        if (existing.Error!.Kind != PaperApiErrorKind.NotFound)
        {
            Message = $"Could not check the existing proposal intent: {PaperPageSupport.Describe(existing.Error!)}";
            return Page();
        }

        CanSubmit = await CheckFreshSignalAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostAsync()
    {
        if (ProposalId is null || ProposalId == Guid.Empty || !SignalKey.IsValid())
        {
            Message = "The proposal intent is invalid. Return to Signals and select a current LONG signal.";
            return Page();
        }

        var existing = await paperApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
        if (existing.IsSuccess)
        {
            return RedirectToPage("/Paper/Details", new { id = ProposalId.Value });
        }

        if (existing.Error!.Kind != PaperApiErrorKind.NotFound)
        {
            Message = $"Could not check the existing proposal intent: {PaperPageSupport.Describe(existing.Error!)} No proposal was created.";
            CanSubmit = false;
            return Page();
        }

        // A create attempt is never made from the page's prior snapshot.
        if (!await CheckFreshSignalAsync())
        {
            return Page();
        }

        var result = await paperApi.CreateProposalAsync(
            ProposalId.Value, SignalKey, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Paper/Details", new { id = ProposalId.Value });
        }

        var error = result.Error!;
        Message = PaperPageSupport.Describe(error);
        RejectionReasons = error.Reasons ?? [];
        if (error.IsUncertain)
        {
            // Resolve an uncertain POST with a read of the same stable UUID, never another POST.
            var lookup = await paperApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
            if (lookup.IsSuccess)
            {
                return RedirectToPage("/Paper/Details", new { id = ProposalId.Value });
            }

            Message = lookup.Error?.Kind == PaperApiErrorKind.NotFound
                ? "The create result is uncertain and this proposal ID is not yet visible. An explicit retry will recheck the same signal and reuse the same proposal ID."
                : "The create result is uncertain and could not be read back. An explicit retry will recheck the same signal and reuse the same proposal ID.";
            CanSubmit = true;
            return Page();
        }

        CanSubmit = PaperPageSupport.IsRetryable(error);
        return Page();
    }

    private async Task<bool> CheckFreshSignalAsync()
    {
        var latest = await backend.GetLatestSignalsAsync(HttpContext.RequestAborted);
        if (!latest.IsSuccess)
        {
            Message = $"Could not verify the current signal: {latest.Error!.Describe()}. No proposal was created.";
            CanSubmit = false;
            return false;
        }

        var matches = latest.Value!.Items.Count(item =>
            item.Status == LatestSignalStatuses.Signal &&
            item.Signal is { Direction: SignalDto.Long } signal &&
            SignalKey.Matches(signal));

        if (matches == 1)
        {
            CanSubmit = true;
            Message = null;
            return true;
        }

        Message = matches == 0
            ? "This exact signal is no longer current or available. No proposal was created."
            : "The backend returned an ambiguous match for this signal key. No proposal was created.";
        CanSubmit = false;
        return false;
    }
}
