
(() => {
  "use strict";

  const style = document.createElement("style");
  style.textContent = `
    #ks-sos { margin:18px auto; padding:20px; border-radius:16px;
      background:#fff5f4; border:1px solid #ffd0cb; color:#252525; }
    #ks-sos h2 { margin:0 0 8px; color:#b4232e; }
    #ks-sos p { font-size:14px; line-height:1.5; }
    #ks-sos-open { width:100%; padding:17px; border:0; border-radius:12px;
      background:#c62828; color:white; font-size:21px; font-weight:800;
      cursor:pointer; }
    #ks-sos-open:hover { background:#a51f28; }
    #ks-sos-form { display:none; margin-top:16px; }
    #ks-sos-form.show { display:block; }
    #ks-sos-form label { display:block; margin:12px 0 5px; font-weight:700; }
    #ks-sos-form input,#ks-sos-form select,#ks-sos-form textarea {
      width:100%; padding:11px; border:1px solid #cbd5df;
      border-radius:8px; box-sizing:border-box; font:inherit; }
    #ks-sos-form textarea { min-height:75px; resize:vertical; }
    #ks-sos-form button { padding:12px 16px; border:0;
      border-radius:8px; cursor:pointer; font-weight:700; }
    #ks-sos-gps { background:#e7eff8; color:#164b78; }
    #ks-sos-submit { background:#c62828; color:white; }
    #ks-sos-cancel { background:#e5e7eb; color:#222; }
    #ks-sos-result { margin-top:12px; padding:12px; border-radius:8px;
      overflow-wrap:anywhere; }
    .ks-sos-actions { display:flex; gap:9px; flex-wrap:wrap; margin-top:14px; }
    .ks-sos-note { color:#725c55; font-size:12px!important; }
    @media(max-width:600px) {
      #ks-sos { margin:12px 0; padding:15px; }
      #ks-sos-open { font-size:19px; }
    }
  `;
  document.head.appendChild(style);

  const section = document.createElement("section");
  section.id = "ks-sos";
  section.innerHTML = `
    <h2>🆘 Emergency SOS</h2>
    <p>Fishermen can report an emergency and share their location with the Kadal Signal system.</p>
    <button id="ks-sos-open" type="button">🆘 SEND EMERGENCY SOS</button>

    <div id="ks-sos-form">
      <label for="ks-sos-category">Emergency type</label>
      <select id="ks-sos-category">
        <option value="engine_failure">Engine failure</option>
        <option value="medical">Medical emergency</option>
        <option value="capsizing">Boat capsizing</option>
        <option value="person_overboard">Person overboard</option>
        <option value="dangerous_weather">Dangerous weather</option>
        <option value="fire_collision">Fire / collision</option>
        <option value="missing_boat">Missing boat</option>
        <option value="other">Other emergency</option>
      </select>

      <label for="ks-sos-people">People affected</label>
      <input id="ks-sos-people" type="number" min="1" max="100" value="1">

      <label for="ks-sos-boat">Boat name</label>
      <input id="ks-sos-boat" maxlength="100" placeholder="Enter boat name">

      <label for="ks-sos-contact">Callback contact</label>
      <input id="ks-sos-contact" maxlength="40" type="tel" placeholder="Phone number">

      <label for="ks-sos-description">Describe the emergency</label>
      <textarea id="ks-sos-description" maxlength="1000" placeholder="What happened?"></textarea>

      <div class="ks-sos-actions">
        <button id="ks-sos-gps" type="button">📍 Capture GPS location</button>
        <a href="tel:112" style="display:inline-flex;align-items:center;padding:10px;color:#b4232e;font-weight:800">Call 112</a>
      </div>

      <p id="ks-sos-location">Location not captured. GPS or manual coordinates required.</p>

      <label for="ks-sos-lat">Latitude (manual fallback)</label>
      <input id="ks-sos-lat" type="number" step="any" placeholder="e.g. 14.1234">

      <label for="ks-sos-lon">Longitude (manual fallback)</label>
      <input id="ks-sos-lon" type="number" step="any" placeholder="e.g. 74.4567">

      <div class="ks-sos-actions">
        <button id="ks-sos-submit" type="button">SUBMIT SOS</button>
        <button id="ks-sos-cancel" type="button">Cancel</button>
      </div>
      <p class="ks-sos-note">Use this prototype for testing. Submitting an SOS does not automatically notify rescue services. For immediate danger, call India's emergency number 112.</p>
      <div id="ks-sos-result" role="status" aria-live="polite"></div>
    </div>
  `;

  const header = document.querySelector("header.top");
  if (header) header.insertAdjacentElement("afterend", section);
  else document.body.prepend(section);

  let gps = null;

  const $ = id => document.getElementById("ks-sos-" + id);

  $("open").addEventListener("click", () => {
    $("form").classList.add("show");
    $("open").textContent = "SOS FORM OPEN";
  });

  $("cancel").addEventListener("click", () => {
    $("form").classList.remove("show");
    $("result").textContent = "";
  });

  $("gps").addEventListener("click", () => {
    const output = $("location");
    if (!navigator.geolocation) {
      output.textContent = "GPS unavailable. Enter coordinates manually.";
      return;
    }

    output.textContent = "Capturing GPS location...";
    navigator.geolocation.getCurrentPosition(position => {
      gps = {
        lat: position.coords.latitude,
        lon: position.coords.longitude,
        accuracy_m: position.coords.accuracy,
        location_source: "gps",
        location_captured_at: new Date(position.timestamp).toISOString()
      };
      $("lat").value = gps.lat;
      $("lon").value = gps.lon;
      output.textContent = `GPS captured. Accuracy: ${Math.round(gps.accuracy_m)} metres`;
    }, error => {
      gps = null;
      output.textContent = "GPS failed: " + error.message +
        ". Enter your coordinates manually.";
    }, { enableHighAccuracy:true, timeout:15000, maximumAge:0 });
  });

  $("submit").addEventListener("click", async () => {
    const result = $("result");
    const latText = $("lat").value.trim();
    const lonText = $("lon").value.trim();

    if ((latText && !lonText) || (!latText && lonText)) {
      result.textContent = "Enter both latitude and longitude.";
      return;
    }

    const manual = latText !== "" && lonText !== "";
    const location = manual
      ? {
          lat:Number(latText),
          lon:Number(lonText),
          location_source:"manual",
          location_captured_at:new Date().toISOString()
        }
      : gps;

    if (!location) {
      result.textContent = "Capture GPS or enter manual coordinates first.";
      return;
    }

    const people = Number($("people").value);
    if (!Number.isInteger(people) || people < 1 || people > 100) {
      result.textContent = "People affected must be between 1 and 100.";
      return;
    }

    if (!Number.isFinite(location.lat) || location.lat < -90 ||
        location.lat > 90 || !Number.isFinite(location.lon) ||
        location.lon < -180 || location.lon > 180) {
      result.textContent = "Invalid GPS coordinates.";
      return;
    }

    const payload = {
      category:$("category").value,
      people_affected:people,
      boat_name:$("boat").value.trim(),
      callback_contact:$("contact").value.trim(),
      description:$("description").value.trim(),
      ...location
    };

    $("submit").disabled = true;
    result.textContent = "Submitting emergency report...";

    try {
      const response = await fetch("/api/sos", {
        method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify(payload)
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || "SOS submission failed");

      result.innerHTML = "";
      const heading = document.createElement("strong");
      heading.textContent = "SOS REPORT RECEIVED";
      const id = document.createElement("p");
      id.textContent = "Incident ID: " + data.incident_id;
      const status = document.createElement("p");
      status.textContent = "Status: " + data.status;
      const warning = document.createElement("p");
      warning.textContent = data.message;
      result.append(heading,id,status,warning);
      result.style.background = "#e5f5ed";
      result.style.color = "#155c3c";
    } catch (error) {
      result.textContent = "Submission failed: " + error.message;
      result.style.background = "#fff0ef";
      result.style.color = "#a51f28";
    } finally {
      $("submit").disabled = false;
    }
  });
})();
