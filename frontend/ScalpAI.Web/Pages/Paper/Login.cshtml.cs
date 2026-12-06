using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using Microsoft.AspNetCore.RateLimiting;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;

namespace ScalpAI.Web.Pages.Paper;

[AllowAnonymous]
[EnableRateLimiting("PaperLogin")]
public sealed class LoginModel(
    IOptions<PaperTradingOptions> options,
    IPasswordHasher<string> passwordHasher) : PageModel
{
    [BindProperty]
    public string Username { get; set; } = string.Empty;

    [BindProperty]
    public string Password { get; set; } = string.Empty;

    public string? ErrorMessage { get; private set; }

    public IActionResult OnGet()
    {
        if (User.Identity?.IsAuthenticated == true)
        {
            return Redirect("/signals");
        }

        return Page();
    }

    public async Task<IActionResult> OnPostAsync()
    {
        var configured = options.Value;
        var configuredUsername = configured.OperatorUsername!;
        var verified = false;
        try
        {
            verified = passwordHasher.VerifyHashedPassword(
                configuredUsername, configured.OperatorPasswordHash!, Password) != PasswordVerificationResult.Failed;
        }
        catch (ArgumentException)
        {
            // A malformed configured hash is a generic authentication failure.
        }
        catch (FormatException)
        {
            // Do not expose password-hash parsing details to the browser.
        }

        if (!FixedTimeEquals(Username, configuredUsername) || !verified)
        {
            ErrorMessage = "Unable to sign in.";
            return Page();
        }

        var claims = new[]
        {
            new Claim(ClaimTypes.Name, configuredUsername),
            new Claim("paper_operator", "true"),
        };
        var identity = new ClaimsIdentity(claims, CookieAuthenticationDefaults.AuthenticationScheme);
        await HttpContext.SignInAsync(
            CookieAuthenticationDefaults.AuthenticationScheme,
            new ClaimsPrincipal(identity),
            new AuthenticationProperties { IsPersistent = false, AllowRefresh = false });

        // A fixed local destination; the request never accepts a return URL.
        return Redirect("/signals");
    }

    private static bool FixedTimeEquals(string supplied, string expected)
    {
        var left = Encoding.UTF8.GetBytes(supplied);
        var right = Encoding.UTF8.GetBytes(expected);
        return left.Length == right.Length && CryptographicOperations.FixedTimeEquals(left, right);
    }
}
