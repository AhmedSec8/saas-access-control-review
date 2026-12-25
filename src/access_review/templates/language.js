(() => {
  // Opens the report in the language of the reader's browser and keeps the page's own language in step with the choice.
  const pages = [...document.querySelectorAll("main")];
  const show = (language) => {
    const page = pages.find((one) => one.lang === language);
    if (!page) return;
    document.getElementById(`show-${language}`).checked = true;
    Object.assign(document.documentElement, { lang: language, dir: page.dir });
    document.title = page.dataset.title;
  };
  for (const page of pages) document.getElementById(`show-${page.lang}`)?.addEventListener("change", () => show(page.lang));
  if (pages.length > 1) show(navigator.languages.map((name) => name.split("-")[0]).find((name) => pages.some((one) => one.lang === name)) ?? "en");
})();
