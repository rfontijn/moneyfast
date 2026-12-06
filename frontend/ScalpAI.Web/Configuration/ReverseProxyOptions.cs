using System.Net;
using System.Net.Sockets;

namespace ScalpAI.Web.Configuration;

public sealed class ReverseProxyOptions
{
    public const string SectionName = "ReverseProxy";

    /// <summary>
    /// Comma-separated IP addresses or CIDR networks of TLS-terminating proxies whose
    /// <c>X-Forwarded-Proto</c> header is trusted. Empty disables forwarded-header processing.
    /// </summary>
    public string? TrustedProxies { get; set; }

    public static bool HasValidTrustedProxies(ReverseProxyOptions options) =>
        TryParseTrustedProxies(options.TrustedProxies, out _, out _);

    public static bool TryParseTrustedProxies(
        string? value, out IReadOnlyList<IPAddress> proxies, out IReadOnlyList<IPNetwork> networks)
    {
        var parsedProxies = new List<IPAddress>();
        var parsedNetworks = new List<IPNetwork>();
        proxies = parsedProxies;
        networks = parsedNetworks;
        if (string.IsNullOrWhiteSpace(value))
        {
            return true;
        }

        foreach (var entry in value.Split(',', StringSplitOptions.TrimEntries))
        {
            if (entry.Contains('/'))
            {
                // A /0 network would trust every peer, which is the same as no proxy restriction.
                if (!IPNetwork.TryParse(entry, out var network) || network.PrefixLength == 0)
                {
                    return false;
                }

                parsedNetworks.Add(network);
            }
            else if (IsExplicitAddress(entry, out var address))
            {
                parsedProxies.Add(address);
            }
            else
            {
                return false;
            }
        }

        return true;
    }

    private static bool IsExplicitAddress(string entry, out IPAddress address)
    {
        address = IPAddress.None;
        if (!IPAddress.TryParse(entry, out var parsed) ||
            parsed.Equals(IPAddress.Any) ||
            parsed.Equals(IPAddress.IPv6Any))
        {
            return false;
        }

        // IPAddress.TryParse also accepts shorthand such as "10" or "10.1"; require a dotted quad.
        if (parsed.AddressFamily == AddressFamily.InterNetwork && entry.Count(c => c == '.') != 3)
        {
            return false;
        }

        address = parsed;
        return true;
    }
}
