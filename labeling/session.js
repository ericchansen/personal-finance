// The shortcut supplies a one-use invitation in the fragment, never a reusable session URL.
const financeAccess = (async () => {
  const ticket = new URLSearchParams(location.hash.slice(1)).get("open");
  if (!ticket) {
    try { return sessionStorage.getItem("finance.access"); } catch { return null; }
  }
  history.replaceState(null, "", location.pathname);
  const response = await fetch("/api/unlock", {method:"POST", headers:{
    Authorization:"Bearer " + ticket, "Content-Type":"application/json"}, body:"{}"});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "Reopen Finance review from Start.");
  try { sessionStorage.setItem("finance.access", result.token); } catch {}
  return result.token;
})();
