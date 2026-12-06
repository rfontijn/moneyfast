using System.Text.RegularExpressions;

namespace ScalpAI.Web.Configuration;

public sealed partial class PaperTradingOptions
{
    public const string SectionName = "PaperTrading";

    public bool Enabled { get; set; }

    public string? OperatorUsername { get; set; }

    public string? OperatorPasswordHash { get; set; }

    public string? BackendOperatorToken { get; set; }

    public static bool HasValidConfiguration(PaperTradingOptions options) =>
        !options.Enabled ||
        (!string.IsNullOrWhiteSpace(options.OperatorUsername) &&
         !string.IsNullOrWhiteSpace(options.OperatorPasswordHash) &&
         IsValidToken(options.BackendOperatorToken));

    public static bool HasSafeBackendBaseUrl(PaperTradingOptions options, Uri? baseUrl) =>
        !options.Enabled ||
        (baseUrl is { IsAbsoluteUri: true } url &&
         (url.Scheme == Uri.UriSchemeHttp || url.Scheme == Uri.UriSchemeHttps) &&
         string.IsNullOrEmpty(url.UserInfo) &&
         string.IsNullOrEmpty(url.Query) &&
         string.IsNullOrEmpty(url.Fragment));

    private static bool IsValidToken(string? token) =>
        token is { Length: >= 43 and <= 256 } && TokenCharacters().IsMatch(token);

    [GeneratedRegex(@"^[A-Za-z0-9_-]+\z", RegexOptions.CultureInvariant)]
    private static partial Regex TokenCharacters();
}
