using System.Text.RegularExpressions;

namespace ScalpAI.Web.Configuration;

/// <summary>
/// The live operator screen (TASK-025F2). Off by default. It reuses the paper operator login and
/// needs its own server-to-server token, distinct from every other backend token.
/// </summary>
public sealed partial class LiveTradingOptions
{
    public const string SectionName = "LiveTrading";

    public bool Enabled { get; set; }

    public string? BackendOperatorToken { get; set; }

    // The only non-loopback host to which the live token may travel over plain HTTP.
    public string? TrustedHttpBackendHost { get; set; }

    public static bool HasValidConfiguration(
        LiveTradingOptions options, bool paperEnabled, params string?[] otherTokens) =>
        !options.Enabled ||
        (paperEnabled &&
         options.BackendOperatorToken is { } token &&
         TokenFormat().IsMatch(token) &&
         !otherTokens.Any(other => string.Equals(token, other, StringComparison.Ordinal)));

    public static bool HasSecureBackendTransport(LiveTradingOptions options, Uri? baseUrl) =>
        RuntimeAdminOptions.HasSecureBackendTransport(
            new RuntimeAdminOptions
            {
                Enabled = options.Enabled,
                TrustedHttpBackendHost = options.TrustedHttpBackendHost,
            },
            baseUrl) &&
        (!options.Enabled ||
         (baseUrl is { IsAbsoluteUri: true } url &&
          string.IsNullOrEmpty(url.UserInfo) &&
          string.IsNullOrEmpty(url.Query) &&
          string.IsNullOrEmpty(url.Fragment)));

    [GeneratedRegex(@"\A[A-Za-z0-9_-]{43,256}\z", RegexOptions.CultureInvariant)]
    private static partial Regex TokenFormat();
}
