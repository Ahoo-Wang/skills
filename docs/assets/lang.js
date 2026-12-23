// Language preference. Loaded synchronously in <head> so a redirect happens
// before the page paints.
//
// - The language links ask with ?lang=, which wins on either page and is
//   remembered. The address keeps it, so the choice holds without storage too.
// - Otherwise a remembered language wins on either page.
// - Otherwise, a visitor landing on the English page whose browser prefers
//   Chinese goes to the Chinese page. A Chinese page opened directly stays.
(function () {
  var KEY = "skills.preferredLanguage";
  var script = document.currentScript;
  var targets = { en: script.getAttribute("data-en"), "zh-CN": script.getAttribute("data-zh") };
  var page = document.documentElement.lang === "zh-CN" ? "zh-CN" : "en";

  function asked() {
    var match = /[?&]lang=(en|zh-CN)(&|$)/.exec(location.search);
    return match && match[1];
  }

  function remember(language) {
    try {
      localStorage.setItem(KEY, language);
    } catch (e) {
      // Storage can be unavailable in private modes; the address still asks.
    }
  }

  function saved() {
    try {
      var value = localStorage.getItem(KEY);
      return targets[value] ? value : null;
    } catch (e) {
      return null;
    }
  }

  function browserLanguage() {
    var languages = navigator.languages && navigator.languages.length ? navigator.languages : [navigator.language];
    return /^zh\b/i.test(languages[0] || "") ? "zh-CN" : "en";
  }

  var choice = asked();
  if (choice) remember(choice);
  var wanted = choice || saved() || (page === "en" ? browserLanguage() : page);
  // The other page decides the same from the same address and storage, and a
  // Chinese page without either stays, so this never goes back and forth.
  if (wanted !== page) location.replace(targets[wanted] + location.search + location.hash);
})();
