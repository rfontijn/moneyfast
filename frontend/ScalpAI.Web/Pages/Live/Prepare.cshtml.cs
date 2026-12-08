using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Live;

/// <summary>
/// Creates a live proposal for one exact, current LONG signal. Creating never approves or sends an
/// order; the backend determines eligibility and every financial term.
/// </summary>
[Authorize(Policy = "PaperOperator")]
public sealed class PrepareModel(BackendApiClient backend, LiveTradingApiClient liveApi) : PageModel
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
            // One stable intent ID per page visit, reused across duplicate submits and explicit retries.
            return RedirectToPage("/Live/Prepare", new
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

        var existing = await liveApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
        if (existing.IsSuccess)
        {
            return RedirectToPage("/Live/Details", new { id = ProposalId.Value });
        }

        if (existing.Error!.Kind != LiveApiErrorKind.NotFound)
        {
            Message = $"Could not check the existing proposal intent: {LivePageSupport.Describe(existing.Error!)}";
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

        var existing = await liveApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
        if (existing.IsSuccess)
        {
            return RedirectToPage("/Live/Details", new { id = ProposalId.Value });
        }

        if (existing.Error!.Kind != LiveApiErrorKind.NotFound)
        {
            Message = $"Could not check the existing proposal intent: {LivePageSupport.Describe(existing.Error!)} " +
                      "No proposal was created.";
            return Page();
        }

        // A create attempt is never made from the page's earlier snapshot.
        if (!await CheckFreshSignalAsync())
        {
            return Page();
        }

        var result = await liveApi.CreateProposalAsync(ProposalId.Value, SignalKey, HttpContext.RequestAborted);
        if (result.IsSuccess)
        {
            return RedirectToPage("/Live/Details", new { id = ProposalId.Value });
        }

        var error = result.Error!;
        Message = LivePageSupport.Describe(error);
        RejectionReasons = error.Reasons ?? [];
        if (error.IsUncertain)
        {
            // Resolve an uncertain create with a read of the same stable ID, never another POST.
            var lookup = await liveApi.GetProposalAsync(ProposalId.Value, HttpContext.RequestAborted);
            if (lookup.IsSuccess)
            {
                return RedirectToPage("/Live/Details", new { id = ProposalId.Value });
            }

            Message = "The create result is uncertain and this proposal ID is not visible. An explicit retry " +
                      "rechecks the same signal and reuses the same proposal ID.";
            CanSubmit = true;
            return Page();
        }

        CanSubmit = error.Kind is not (LiveApiErrorKind.Conflict or LiveApiErrorKind.Unprocessable or
                                       LiveApiErrorKind.NotFound or LiveApiErrorKind.Unauthorized);
        return Page();
    }

    private async Task<bool> CheckFreshSignalAsync()
    {
        var latest = await backend.GetLatestSignalsAsync(HttpContext.RequestAborted);
        if (!latest.IsSuccess)
        {
            Message = $"Could not verify the current signal: {latest.Error!.Describe()}. No proposal was created.";
            return false;
        }

        var matches = latest.Value!.Items.Count(item =>
            item.Status == LatestSignalStatuses.Signal &&
            item.Signal is { Direction: SignalDto.Long } signal &&
            SignalKey.Matches(signal));
        if (matches == 1)
        {
            Message = null;
            return true;
        }

        Message = matches == 0
            ? "This exact signal is no longer current or available. No proposal was created."
            : "The backend returned an ambiguous match for this signal key. No proposal was created.";
        return false;
    }
}
