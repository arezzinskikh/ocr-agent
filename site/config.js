// Runtime settings for the site. Edit this file in site/dist/ on the server; no rebuild needed.
window.SIMAN_CONFIG = {
  // Where the trial calls the API. "" = same origin (nginx proxies /v1/demo/ to the API).
  // Set a full URL such as "https://api.example.com" when the API lives on another host
  // (then add the site's origin to the API's ALLOWED_ORIGINS).
  apiBase: "",
  // Optional link to the API documentation (e.g. "https://api.example.com/docs"). Hidden when empty.
  docsUrl: ""
};
