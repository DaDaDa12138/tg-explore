/* Resolve the theme before the first paint so the shell never flashes.
 *
 * This used to be an inline <script> in index.html. Moving it to a file lets
 * the app ship a strict Content-Security-Policy (script-src 'self') without a
 * per-build hash. It stays a classic blocking script on purpose: defer would
 * run after the first paint and the dark shell would flash light.
 */
(function () {
  try {
    var stored = localStorage.getItem("tgcopy.theme") || "system";
    var dark =
      stored === "dark" ||
      (stored === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
    document.documentElement.classList.toggle("dark", dark);
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
  } catch (error) {
    /* private mode: fall back to the dark shell */
  }
})();
