/*
 * Newsletter image-upload setup hook (issue #1374, PR review P1).
 *
 * Newsletter editors upload images to the gated, publication-scoped
 * endpoint (newsletters:manage_image_upload), not the generic public
 * /members/tinymce-upload/ endpoint. django-tinymce resolves string-valued
 * options like `setup` via window[name] at editor init, so the widget's
 * mce_attrs reference `newsletterImageUploadSetup` and this file defines
 * it. LOAD ORDER: after the TinyMCE library, before DOMContentLoaded —
 * the same contract as static/js/tinymce-youtube-fix.js.
 *
 * Fail-safe: even if this script never loads, the widgets override
 * `images_upload_url` to the gated endpoint, so an upload attempt falls
 * back to TinyMCE's built-in handler, which cannot send a CSRF token to
 * that endpoint and is rejected with 403 — it can never reach the public
 * upload path.
 */
(function () {
  "use strict";

  function readCsrfToken() {
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function newsletterImageUploadSetup(editor) {
    // Replace the built-in handler with one that posts the CSRF header the
    // gated endpoint requires and reads the {"location": ...} JSON reply.
    editor.settings.images_upload_handler = function (blobInfo, progress) {
      return new Promise(function (resolve, reject) {
        var xhr = new XMLHttpRequest();
        xhr.open("POST", editor.settings.images_upload_url, true);
        xhr.withCredentials = true;
        xhr.setRequestHeader("X-CSRFToken", readCsrfToken());
        xhr.upload.onprogress = function (event) {
          if (event.lengthComputable) {
            progress(event.loaded / event.total);
          }
        };
        xhr.onload = function () {
          var body = null;
          try {
            body = JSON.parse(xhr.responseText);
          } catch (err) {
            body = null;
          }
          if (xhr.status === 403) {
            reject({
              message:
                "Image upload was rejected (session may have expired — " +
                "reload the page and try again).",
            });
          } else if (xhr.status >= 200 && xhr.status < 300 && body && body.location) {
            resolve(body.location);
          } else {
            reject({
              message:
                (body && body.error) ||
                "Image upload failed. Please try again.",
            });
          }
        };
        xhr.onerror = function () {
          reject({ message: "Image upload failed: network error." });
        };
        var form = new FormData();
        form.append("file", blobInfo.blob(), blobInfo.filename());
        xhr.send(form);
      });
    };
  }

  window.newsletterImageUploadSetup = newsletterImageUploadSetup;
})();
