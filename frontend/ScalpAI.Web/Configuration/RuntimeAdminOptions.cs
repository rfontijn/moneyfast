using System.Text.RegularExpressions;

namespace ScalpAI.Web.Configuration;

public sealed partial class RuntimeAdminOptions
{
    public const string SectionName = "RuntimeAdmin";

    public bool Enabled { get; set; }

    public string? BackendToken { get; set; }

    // The only non-loopback host to which the admin token may travel over plain HTTP.
    public string? TrustedHttpBackendHost { get; set; }

    public static bool HasValidConfiguration(
        RuntimeAdminOptions options, bool paperEnabled, string? paperToken, string? eventsToken) =>
        !options.Enabled ||
        (paperEnabled &&
         options.BackendToken is { } token &&
         TokenFormat().IsMatch(token) &&
         !string.Equals(token, paperToken, StringComparison.Ordinal) &&
         !string.Equals(token, eventsToken, StringComparison.Ordinal));

    public static bool HasSecureBackendTransport(RuntimeAdminOptions options, Uri? baseUrl)
    {
        var trustedHost = options.TrustedHttpBackendHost;
        if (!string.IsNullOrEmpty(trustedHost) && !SingleLabelHost().IsMatch(trustedHost))
        {
            return false;
        }

        if (!options.Enabled)
        {
            return true;
        }

        if (baseUrl is not { IsAbsoluteUri: true } url)
        {
            return false;
        }

        if (url.Scheme == Uri.UriSchemeHttps)
        {
            return true;
        }

        // Plain HTTP only stays on the host itself or on one explicitly named single-label host,
        // such as a Compose service name, which public DNS cannot resolve.
        return url.Scheme == Uri.UriSchemeHttp &&
               (url.IsLoopback ||
                (!string.IsNullOrEmpty(trustedHost) &&
                 url.HostNameType == UriHostNameType.Dns &&
                 string.Equals(url.Host, trustedHost, StringComparison.OrdinalIgnoreCase)));
    }

    [GeneratedRegex(@"\A[A-Za-z0-9_-]{43,256}\z", RegexOptions.CultureInvariant)]
    private static partial Regex TokenFormat();

    [GeneratedRegex(@"\A(?=[0-9-]*[A-Za-z])[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\z",
        RegexOptions.CultureInvariant)]
    private static partial Regex SingleLabelHost();
}
