/* iot-core dashboard runtime.
 * Loads a declarative spec, connects to MQTT-over-WebSocket, binds widgets to canonical topics.
 * History charts pull from the historian read API (spec.api); camera cards stream WebRTC from
 * go2rtc (spec.video). Threshold alerts raise
 * notifications while the PWA is open. Role-based views: ?role=viewer hides operator
 * pages/cards and disables writes (UI scoping only — real enforcement is the broker ACL).
 */
(function () {
  "use strict";

  var spec, client, role;
  var cards = [];                 // {def, el, update(env), dispose?()}
  var byTopic = {};               // topic -> [cards]
  var watchers = [];              // {pattern, card}: cards that watch a `+` topic (card.watch)
  var history = {};               // topic -> [values] for sparklines
  var alertState = {};            // card title -> currently alerting?

  // ---- value formatting (driven by the spec's `format`, canonical units assumed) ----
  function fmtPower(w) {
    var a = Math.abs(w);
    if (a >= 1e6) return (w / 1e6).toFixed(2) + " MW";
    if (a >= 1e3) return (w / 1e3).toFixed(2) + " kW";
    return Math.round(w) + " W";
  }
  function fmtEnergy(wh) {
    var a = Math.abs(wh);
    if (a >= 1e6) return (wh / 1e6).toFixed(2) + " MWh";
    if (a >= 1e3) return (wh / 1e3).toFixed(2) + " kWh";
    return Math.round(wh) + " Wh";
  }
  function fmtValue(def, v) {
    switch (def.format) {
      case "power": return fmtPower(v);
      case "energy": return fmtEnergy(v);
      case "percent": return (v <= 1 ? v * 100 : v).toFixed(1) + "%";
      case "temperature": return (+v).toFixed(1) + " °C";
      case "number": return (+v).toFixed(2) + (def.unit ? " " + def.unit : "");
      default: return String(v);
    }
  }

  function sparkline(topic) {
    var vals = history[topic] || [];
    if (vals.length < 2) return "";
    var w = 140, h = 34, min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
    var span = (max - min) || 1;
    var pts = vals.map(function (v, i) {
      var x = (i / (vals.length - 1)) * w;
      var y = h - ((v - min) / span) * (h - 4) - 2;
      return x.toFixed(1) + "," + y.toFixed(1);
    }).join(" ");
    return '<svg class="spark" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">' +
      '<polyline fill="none" stroke="var(--brand)" stroke-width="2" points="' + pts + '"/></svg>';
  }

  // ---- alerts -> notification (rising edge only; needs the bell enabled) ----
  function notify(title, body) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    if (!navigator.serviceWorker) return;
    navigator.serviceWorker.getRegistration().then(function (reg) {
      if (reg) reg.showNotification("⚠ " + title, { body: body, icon: "icon.svg", tag: title });
    });
  }
  function checkAlert(def, el, env) {
    if (!def.alert) return;
    var frac = env.v <= 1 ? env.v : env.v / 100;   // normalized for `below` fraction alerts
    var active = (def.alert.below != null && frac < def.alert.below) ||
                 (def.alert.above != null && +env.v > def.alert.above);
    el.classList.toggle("alert", !!active);
    if (active && !alertState[def.title]) notify(def.title, fmtValue(def, env.v));
    alertState[def.title] = !!active;
  }

  // ---- card factories ----
  function makeMetric(def) {
    var el = card(def.title);
    var val = add(el, "div", "value", "—");
    var sparkHost = add(el, "div", "");
    return { def: def, el: el, update: function (env) {
      pushHistory(def.bind, env.v, def.history);
      val.innerHTML = fmtValue(def, env.v);
      staleness(val, env);
      if (def.history) sparkHost.innerHTML = sparkline(def.bind);
      checkAlert(def, el, env);
    }};
  }

  function makeGauge(def) {
    var el = card(def.title);
    var val = add(el, "div", "value", "—");
    var wrap = add(el, "div", "gauge-wrap");
    var bar = add(wrap, "div", "gauge-bar");
    var fill = add(bar, "div", "gauge-fill");
    var sub = add(wrap, "div", "sub", def.min + "–" + def.max);
    return { def: def, el: el, update: function (env) {
      val.innerHTML = (+env.v).toFixed(1) + '<span class="u">' + (env.u || "") + "</span>";
      var pct = Math.max(0, Math.min(1, (env.v - def.min) / (def.max - def.min)));
      fill.style.width = (pct * 100).toFixed(0) + "%";
      var warn = def.warn && (env.v < def.warn[0] || env.v > def.warn[1]);
      fill.classList.toggle("warn", !!warn);
      staleness(val, env);
    }};
  }

  function makeSourceSplit(def) {
    var el = card(def.title);
    var val = add(el, "div", "value", "—");
    var badge = add(el, "span", "badge", "…");
    return { def: def, el: el, update: function (env) {
      val.innerHTML = fmtPower(env.v);
      var src = env.src || "unknown";
      badge.textContent = src;
      badge.className = "badge " + src;
      staleness(val, env);
    }};
  }

  function canWrite(def) {
    var allowed = def.writeRoles || ["operator"];
    return allowed.indexOf(role) !== -1;
  }

  function makeSwitch(def) {
    var el = card(def.title);
    var row = add(el, "div", "switch");
    var label = add(row, "span", "sub", "—");
    var tog = add(row, "button", "toggle");
    var pending = false;
    if (!canWrite(def)) tog.classList.add("readonly");
    tog.addEventListener("click", function () {
      if (!client || pending || !canWrite(def)) return;
      var next = tog.classList.contains("on") ? "off" : "on";
      pending = true; tog.classList.add("pending");
      client.publish(def.write, JSON.stringify(next), { qos: 1 });
      setTimeout(function () { pending = false; tog.classList.remove("pending"); }, 3000);
    });
    return { def: def, el: el, update: function (env) {
      var on = env.v === "on" || env.v === 1 || env.v === true;
      tog.classList.toggle("on", on);
      tog.classList.remove("pending"); pending = false;
      label.textContent = on ? "ON" : "OFF";
      staleness(label, env);
    }};
  }

  // ---- "Add a device": open joining on a radio hub (docs/radios.md §3) ----
  // Binds the hub's hub.permit_join (seconds of joining left), writes the seconds to open it
  // and 0 to close it, and watches every device descriptor in the site to show which devices
  // reach the site through this hub and which joined while it was open. A hub with a Matter
  // controller (def.code: its hub.pair_code topic) also pairs a Matter device by the code on it.
  var PAIR_ERRORS = {
    invalid_code: "That isn't a Matter code. It is the 11 digits printed on the device, or the text under its QR code.",
    wrong_code: "The device refused that code. Check the digits, or reset the device and try again.",
    not_found: "No device answered. Switch it on close to the hub, put it in pairing mode (a new or reset device is), and try again.",
    unreachable: "The device was found but stopped answering. Move it closer to the hub and try again.",
    untrusted: "This hub does not accept that device's certificate."
  };
  function makePair(def) {
    var el = card(def.title || "Add a device"); el.classList.add("wide");
    var zigbee = def.zigbee !== false;
    var status = add(el, "div", "sub", zigbee ? "Pairs a new device with this hub." : "");
    var row = add(el, "div", "switch");
    var count = add(row, "span", "sub", "");
    var btn = add(row, "button", "pair-btn", "Add a device");
    if (!zigbee) btn.hidden = true;
    var codeMsg = null, codeIn = null, codeBtn = null, pairingId = null;
    if (def.code) {
      var codeRow = add(el, "div", "pair-code");
      codeIn = add(codeRow, "input", "code-input");
      codeIn.placeholder = "e.g. 3497-011-2332"; codeIn.maxLength = 40;
      codeIn.setAttribute("aria-label", "Matter pairing code"); codeIn.autocomplete = "off";
      codeBtn = add(codeRow, "button", "pair-btn", "Pair");
      codeMsg = add(el, "div", "sub", "A Matter device: type the code printed on it or under its QR code.");
      if (!canWrite(def)) { codeIn.disabled = true; codeBtn.disabled = true; codeBtn.classList.add("readonly"); }
    }
    var listEl = add(el, "ul", "hub-devices");
    var left = 0, at = 0, openedAt = 0, before = null;
    var onHub = {}, isNew = {}, editing = null;
    // ms/<site>/<hub>/main/hub.permit_join/cmd -> ms/<site>
    var sitePrefix = (def.write || "").split("/").slice(0, 2).join("/");
    if (!canWrite(def)) { btn.disabled = true; btn.classList.add("readonly"); }

    function remaining() { return Math.max(0, left - Math.floor((Date.now() - at) / 1000)); }
    function mmss(s) { return Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2); }
    function paint() {
      var s = remaining();
      var n = Object.keys(onHub).length;
      count.textContent = n + (n === 1 ? " device" : " devices") + " on this hub";
      if (s > 0) {
        status.textContent = "Pairing is on, " + mmss(s) + " left. Switch the new device on, " +
          "or hold its pairing button until its light blinks.";
        btn.textContent = "Stop";
        el.classList.add("pairing");
      } else {
        status.textContent = zigbee ? "Pairs a new device with this hub." : "";
        btn.textContent = "Add a device";
        el.classList.remove("pairing");
      }
      paintList();
    }
    // the hub's devices, newest pairing first; each can be given the name people call it
    function paintList() {
      if (editing) return;                       // don't wipe a name being typed
      listEl.innerHTML = "";
      Object.keys(onHub).sort(function (a, b) {
        return (isNew[b] ? 1 : 0) - (isNew[a] ? 1 : 0) || a.localeCompare(b);
      }).forEach(function (id) {
        var desc = onHub[id];
        var li = add(listEl, "li", isNew[id] ? "new" : "");
        var saving = desc.pendingName && desc.pendingName !== desc.name;
        add(li, "span", "dev-name", saving ? desc.pendingName : (desc.name || id));
        if (saving) add(li, "span", "sub", "saving…");
        add(li, "span", "sub", (desc.name ? id + " · " : "") + (desc.model || "") + (isNew[id] ? " · just joined" : ""));
        if (canWrite(def) && client) {
          var b = add(li, "button", "name-btn", desc.name ? "Rename" : "Name it");
          b.addEventListener("click", function () { edit(li, id, desc.name || ""); });
        }
      });
    }
    function edit(li, id, current) {
      editing = id;
      li.innerHTML = "";
      var input = add(li, "input", "name-input");
      input.value = current; input.maxLength = 40;
      input.placeholder = "e.g. Greenhouse fan";
      var save = add(li, "button", "name-btn", "Save");
      var cancel = add(li, "button", "name-btn ghost", "Cancel");
      function done() { editing = null; paintList(); }
      function send() {
        var name = input.value.replace(/\s+/g, " ").trim();
        if (!name || name === current) return done();
        client.publish(sitePrefix + "/" + id + "/main/device.name/cmd", JSON.stringify(name), { qos: 1 });
        editing = null;
        onHub[id] = Object.assign({}, onHub[id], { pendingName: name });
        paintList();
      }
      save.addEventListener("click", send);
      cancel.addEventListener("click", done);
      input.addEventListener("keydown", function (e) {
        if (e.key === "Enter") send(); else if (e.key === "Escape") done();
      });
      input.focus();
    }
    function pairByCode() {
      if (!client || !canWrite(def) || pairingId) return;
      var raw = codeIn.value.trim(), digits = raw.replace(/[\s-]/g, "");
      var code = /^MT:/i.test(raw) ? "MT:" + raw.slice(3) : digits;
      if (!(/^MT:./.test(code) || /^(\d{11}|\d{21})$/.test(code))) {
        codeMsg.textContent = PAIR_ERRORS.invalid_code; return;
      }
      pairingId = "pair-" + Date.now().toString(36);
      before = Object.assign({}, onHub); openedAt = Date.now();
      client.publish(def.code + "/cmd", JSON.stringify({ v: code, id: pairingId, by: "dashboard" }), { qos: 1 });
      codeBtn.disabled = true; codeBtn.classList.add("pending"); el.classList.add("pairing");
      codeMsg.textContent = "Pairing… this can take two or three minutes. Keep the device switched on, close to the hub.";
    }
    function pairResult(ack) {
      if (!ack || ack.id !== pairingId) return;
      pairingId = null;
      codeBtn.disabled = false; codeBtn.classList.remove("pending"); el.classList.remove("pairing");
      if (ack.ok) { codeIn.value = ""; codeMsg.textContent = "Paired. It is in the list below: give it a name."; }
      else codeMsg.textContent = PAIR_ERRORS[ack.err] || "Pairing failed. Try again.";
    }
    if (def.code) {
      codeBtn.addEventListener("click", pairByCode);
      codeIn.addEventListener("keydown", function (e) { if (e.key === "Enter") pairByCode(); });
    }
    btn.addEventListener("click", function () {
      if (!client || !canWrite(def)) return;
      var open = remaining() > 0;
      if (!open) { before = Object.assign({}, onHub); openedAt = Date.now(); joined = []; }
      client.publish(def.write, JSON.stringify(open ? 0 : (def.seconds || 120)), { qos: 1 });
      btn.classList.add("pending");
      setTimeout(function () { btn.classList.remove("pending"); }, 3000);
    });
    var timer = setInterval(paint, 1000);
    paint();
    return { def: def, el: el,
      topics: [def.bind].concat(def.code ? [def.code + "/ack"] : []),
      update: function (env, topic) {
        if (def.code && topic === def.code + "/ack") { pairResult(env); return; }
        left = Math.round(+env.v) || 0; at = Date.now();
        btn.classList.remove("pending");
        paint();
      },
      meta: function (desc) {
        if (!desc || desc.via !== def.hub || !desc.device_id) return;
        var first = !onHub[desc.device_id];
        onHub[desc.device_id] = desc;
        if (first && before && openedAt && !before[desc.device_id]) isNew[desc.device_id] = true;
        paint();
      },
      dispose: function () { clearInterval(timer); } };
  }

  // ---- history chart (historian read API) ----
  function makeChart(def) {
    var el = card(def.title); el.classList.add("wide");
    var val = add(el, "div", "value", "—");
    var host = add(el, "div", "chart-host");
    var meta = add(el, "div", "sub", "loading…");

    function draw(rows) {
      rows = rows.filter(function (r) { return r.avg != null; });
      if (!rows.length) { host.innerHTML = ""; meta.textContent = "no history yet"; return; }
      if (rows.length === 1) rows = [rows[0], rows[0]];  // single bucket -> flat line, not an invisible point
      var w = 600, h = 120, pad = 4;
      var lo = Math.min.apply(null, rows.map(function (r) { return r.min; }));
      var hi = Math.max.apply(null, rows.map(function (r) { return r.max; }));
      var span = (hi - lo) || 1, n = rows.length;
      function pt(v, i) {
        var x = pad + (n > 1 ? (i / (n - 1)) * (w - 2 * pad) : (w - 2 * pad) / 2);
        var y = h - pad - ((v - lo) / span) * (h - 2 * pad);
        return x.toFixed(1) + "," + y.toFixed(1);
      }
      var line = rows.map(function (r, i) { return pt(r.avg, i); }).join(" ");
      var band = rows.map(function (r, i) { return pt(r.max, i); })
        .concat(rows.slice().reverse().map(function (r, i) { return pt(r.min, n - 1 - i); }))
        .join(" ");
      host.innerHTML =
        '<svg class="chart" viewBox="0 0 ' + w + " " + h + '" preserveAspectRatio="none">' +
        '<polygon class="chart-band" points="' + band + '"/>' +
        '<polyline class="chart-line" fill="none" stroke-width="2" points="' + line + '"/></svg>';
      val.innerHTML = fmtValue(def, rows[n - 1].avg);
      meta.textContent = fmtValue(def, lo) + " – " + fmtValue(def, hi) +
        " · last " + (def.hours || 24) + "h · " + (def.bucket || "15 minutes") + " buckets";
    }

    function refresh() {
      if (!spec.api) {
        meta.textContent = spec.lan ? "history is on iot.microscale.net: this is the hub's own copy"
                                    : "no historian api configured";
        return;
      }
      var end = new Date(), start = new Date(end.getTime() - (def.hours || 24) * 3600e3);
      var q = "metric=" + encodeURIComponent(def.metric) +
        "&device=" + encodeURIComponent(def.device) +
        "&channel=" + encodeURIComponent(def.channel || "main") +
        "&bucket=" + encodeURIComponent(def.bucket || "15 minutes") +
        "&start=" + start.toISOString() + "&end=" + end.toISOString();
      fetch(spec.api + "/" + spec.site + "/readings?" + q, { headers: apiHeaders() })
        .then(function (r) { return r.json(); })
        .then(function (d) { draw(d.rows || []); })
        .catch(function () { meta.textContent = "history unavailable"; });
    }

    refresh();
    var timer = setInterval(refresh, (def.refresh || 60) * 1000);
    return { def: def, el: el, update: function () {},
             dispose: function () { clearInterval(timer); } };
  }

  // ---- camera (live WebRTC from go2rtc; the overlay from canonical topics) ----
  // Video never touches MQTT or the historian. The card trades an SDP offer for an answer
  // with go2rtc at spec.video (POST <video>/webrtc?src=<stream>, the WHEP-style call go2rtc
  // serves directly and Frigate proxies under /api/go2rtc) and the media flows peer to peer.
  // MQTT supplies only what Frigate concluded: online, motion, people in view.
  var SOUND_LABEL = { alarm: "alarm sounding", gunshot: "gunshot", glass_break: "glass breaking",
                      shouting: "shouting", speech: "voices", animal: "animal" };
  var SOUND_URGENT = { alarm: true, gunshot: true, glass_break: true };

  function makeCamera(def) {
    var el = card(def.title); el.classList.add("camera");
    var frame = add(el, "div", "cam-frame");
    var video = add(frame, "video");
    video.muted = true; video.autoplay = true; video.playsInline = true;
    video.setAttribute("playsinline", "");      // iOS: inline, not fullscreen
    var state = add(frame, "div", "cam-state", "connecting…");
    // Browsers only autoplay muted video, so sound is one deliberate tap away — and the
    // button exists only once the stream has actually delivered an audio track.
    var mute = add(frame, "button", "cam-mute", "🔇");
    mute.hidden = true; mute.title = "Unmute";
    var wantSound = false;
    mute.addEventListener("click", function () {
      wantSound = !wantSound; video.muted = !wantSound;
      mute.textContent = wantSound ? "🔊" : "🔇";
      mute.title = wantSound ? "Mute" : "Unmute";
    });
    var chips = add(el, "div", "cam-chips");
    var online = add(chips, "span", "chip", "");
    var motion = add(chips, "span", "chip motion", "motion");
    var people = add(chips, "span", "chip", "");
    var sound = add(chips, "span", "chip", "");
    online.hidden = motion.hidden = people.hidden = sound.hidden = true;
    // transcripts arrive only for cameras the site forwards them from, and are never
    // retained — so this shows what is being said now, and fades
    var caption = add(el, "div", "cam-caption", "");
    var captionTimer = null;
    caption.hidden = true;

    var pc = null, retry = null, delay = 2000, disposed = false;

    function status(text) { state.textContent = text; state.hidden = !text; }
    function teardown() {
      if (pc) { pc.close(); pc = null; }
      video.srcObject = null;
      mute.hidden = true;
    }
    function schedule() {
      if (disposed || retry || document.hidden) return;
      retry = setTimeout(function () { retry = null; start(); }, delay);
      delay = Math.min(delay * 2, 60000);       // a dead camera must not hammer a 4G link
    }
    // go2rtc takes the whole offer in one POST (no trickle), so wait for ICE gathering —
    // bounded, because a browser with no usable interface can sit in "gathering" for ages
    function gathered(conn) {
      return new Promise(function (resolve) {
        if (conn.iceGatheringState === "complete") return resolve();
        var t = setTimeout(resolve, 2000);
        conn.addEventListener("icegatheringstatechange", function () {
          if (conn.iceGatheringState === "complete") { clearTimeout(t); resolve(); }
        });
      });
    }
    function start() {
      teardown();
      if (disposed || document.hidden) return;
      if (!spec.video) { status("no video endpoint configured"); return; }
      status("connecting…");
      var mine = pc = new RTCPeerConnection({ iceServers: spec.iceServers || [] });
      var media = new MediaStream();
      video.srcObject = media;
      mine.addTransceiver("video", { direction: "recvonly" });
      mine.addTransceiver("audio", { direction: "recvonly" });
      mine.ontrack = function (e) {
        media.addTrack(e.track);
        if (e.track.kind === "audio") { mute.hidden = false; video.muted = !wantSound; }
      };
      mine.onconnectionstatechange = function () {
        if (pc !== mine) return;
        if (mine.connectionState === "connected") { status(""); delay = 2000; }
        if (mine.connectionState === "failed") { status("stream lost — retrying"); teardown(); schedule(); }
      };
      var headers = apiHeaders(); headers["Content-Type"] = "application/sdp";
      mine.createOffer()
        .then(function (offer) { return mine.setLocalDescription(offer); })
        .then(function () { return gathered(mine); })
        .then(function () {
          return fetch(spec.video + "/webrtc?src=" + encodeURIComponent(def.stream),
                       { method: "POST", headers: headers, body: mine.localDescription.sdp });
        })
        .then(function (r) {
          if (r.status === 401 || r.status === 403) throw new Error("no access to video");
          if (!r.ok) throw new Error("video unavailable (" + r.status + ")");
          return r.text();
        })
        .then(function (answer) {
          if (pc === mine) return mine.setRemoteDescription({ type: "answer", sdp: answer });
        })
        .catch(function (e) {
          if (pc !== mine) return;
          status((e && e.message) || "video unavailable"); teardown(); schedule();
        });
    }
    // A hidden tab streams to nobody: drop the connection and pick it up again on return.
    // On a metered uplink this is most of the bandwidth a wall-mounted dashboard would use.
    function onVisibility() {
      if (document.hidden) { clearTimeout(retry); retry = null; teardown(); status("paused"); }
      else { delay = 2000; start(); }
    }
    document.addEventListener("visibilitychange", onVisibility);
    start();

    var base = def.device ? "ms/" + spec.site + "/" + def.device : null;
    return {
      def: def, el: el,
      topics: base ? [base + "/$online", base + "/main/security.motion",
                      base + "/main/environment.occupancy", base + "/main/security.sound",
                      base + "/main/security.transcript"] : [],
      update: function (env, topic) {
        if (/\/\$online$/.test(topic)) {
          online.hidden = false;
          online.textContent = env === true ? "online" : "camera offline";
          online.className = "chip " + (env === true ? "ok" : "bad");
        } else if (/security\.motion$/.test(topic)) {
          motion.hidden = env.v !== true;
        } else if (/security\.transcript$/.test(topic)) {
          caption.textContent = "“" + env.v + "”"; caption.hidden = false;
          clearTimeout(captionTimer);
          captionTimer = setTimeout(function () { caption.hidden = true; }, 20000);
        } else if (/security\.sound$/.test(topic)) {
          sound.hidden = !env.v || env.v === "none";
          sound.textContent = SOUND_LABEL[env.v] || env.v;
          sound.className = "chip " + (SOUND_URGENT[env.v] ? "bad" : "");
        } else if (/environment\.occupancy$/.test(topic)) {
          people.hidden = !(env.v > 0);
          people.textContent = env.v === 1 ? "1 person" : env.v + " people";
        }
      },
      dispose: function () {
        disposed = true; clearTimeout(retry); clearTimeout(captionTimer);
        document.removeEventListener("visibilitychange", onVisibility);
        teardown();
      }
    };
  }

  var FACTORY = { metric: makeMetric, gauge: makeGauge, "source-split": makeSourceSplit,
                  switch: makeSwitch, chart: makeChart, pair: makePair,
                  camera: makeCamera };

  // MQTT topic filter match, for card.watch ('+' one level, '#' the rest)
  function matches(pattern, topic) {
    var p = pattern.split("/"), t = topic.split("/");
    for (var i = 0; i < p.length; i++) {
      if (p[i] === "#") return true;
      if (i >= t.length || (p[i] !== "+" && p[i] !== t[i])) return false;
    }
    return p.length === t.length;
  }

  // ---- dom helpers ----
  function card(title) {
    var el = document.createElement("div"); el.className = "card";
    add(el, "div", "title", title);
    return el;
  }
  function add(parent, tag, cls, text) {
    var e = document.createElement(tag); if (cls) e.className = cls;
    if (text != null) e.textContent = text; parent.appendChild(e); return e;
  }
  function pushHistory(topic, v, keep) {
    var n = parseInt(keep, 10) || 60;
    (history[topic] = history[topic] || []).push(v);
    if (history[topic].length > n) history[topic].shift();
  }
  function staleness(node, env) { node.classList.toggle("stale", env.q === "stale" || env.q === "bad"); }
  function visibleTo(def) { return !def.roles || def.roles.indexOf(role) !== -1; }

  // ---- pages ----
  var pageIdx = [];               // rendered tab order -> spec.pages index

  function renderPage(idx) {
    var grid = document.getElementById("grid"); grid.innerHTML = "";
    cards.forEach(function (c) { if (c.dispose) c.dispose(); });
    cards = []; byTopic = {}; watchers = [];
    spec.pages[idx].cards.filter(visibleTo).forEach(function (def) {
      var f = FACTORY[def.type]; if (!f) return;
      var c = f(def); grid.appendChild(c.el); cards.push(c);
      // most cards follow one topic; a camera follows several (online, motion, people)
      (c.topics || (def.bind ? [def.bind] : [])).forEach(function (t) {
        (byTopic[t] = byTopic[t] || []).push(c);
      });
      if (def.watch && c.meta) watchers.push({ pattern: def.watch, card: c });
    });
    if (client && client.connected) subscribeAll();
    document.querySelectorAll("#tabs button").forEach(function (b, i) {
      b.classList.toggle("active", pageIdx[i] === idx);
    });
  }

  function subscribeAll() {
    Object.keys(byTopic).forEach(function (t) { client.subscribe(t, { qos: 1 }); });
    watchers.forEach(function (w) { client.subscribe(w.pattern, { qos: 1 }); });
  }

  // ---- boot ----
  function conn(state, text) {
    var c = document.getElementById("conn");
    c.className = "conn " + state; c.textContent = text;
  }

  function applyTheme(theme) {
    if (!theme) return;
    if (theme.brand) document.documentElement.style.setProperty("--brand", theme.brand);
    if (theme.mode === "dark") document.documentElement.classList.add("dark");
    if (theme.logo) {
      var img = document.createElement("img");
      img.src = theme.logo; img.alt = ""; img.className = "logo";
      var h1 = document.getElementById("site-title");
      h1.parentNode.insertBefore(img, h1);
    }
  }

  // Shown when the spec is refused: this dashboard is private and the link carries the key.
  function needAccess() {
    conn("off", "no access");
    document.getElementById("site-title").textContent = "Microscale IoT";
    document.getElementById("tabs").innerHTML = "";
    var g = document.getElementById("grid");
    g.innerHTML = "";
    var el = document.createElement("div");
    el.className = "card wide notice";
    el.innerHTML =
      '<div class="title">Access required</div>' +
      "<p>This dashboard is private. Open it with the access link you were sent — " +
      "the link carries your key, and your browser remembers it afterwards.</p>" +
      "<p class=\"sub\">If the link has expired, ask whoever manages your site for a new one.</p>";
    g.appendChild(el);
  }

  function setupBell() {
    if (!("Notification" in window)) return;
    var bell = document.getElementById("bell");
    bell.hidden = false;
    function paint() { bell.classList.toggle("on", Notification.permission === "granted"); }
    bell.addEventListener("click", function () {
      Notification.requestPermission().then(paint);
    });
    paint();
  }

  // credential for secured brokers/APIs (EMQX JWT): ?token=... once, then remembered
  var token = null;
  function loadToken() {
    var q = new URLSearchParams(location.search).get("token");
    try {
      if (q) localStorage.setItem("ms-token", q);
      token = q || localStorage.getItem("ms-token");
    } catch (e) { token = q; }
  }
  function apiHeaders() { return token ? { "Authorization": "Bearer " + token } : {}; }

  // the spec is access-controlled, so the token must be known before we ask for it
  loadToken();
  // The manifest is access-controlled like the spec, and a browser fetches it with NO
  // credentials and no query string. A static <link rel="manifest"> in the head is therefore
  // requested — and refused — before this script ever runs, which breaks installing the PWA
  // on a gated deployment. Creating the link here, after the token is known, means the one
  // fetch that happens carries it.
  (function () {
    var link = document.createElement("link");
    link.rel = "manifest";
    link.href = token
      ? "manifest.webmanifest?token=" + encodeURIComponent(token)
      : "manifest.webmanifest";
    document.head.appendChild(link);
  })();

  fetch("dashboard.json", { headers: apiHeaders() }).then(function (r) {
    if (r.status === 401 || r.status === 403) { needAccess(); throw new Error("unauthorized"); }
    if (!r.ok) throw new Error("spec http " + r.status);
    return r.json();
  }).then(function (s) {
    spec = s;
    // the landing page reads these to offer "open your dashboard" to a returning visitor
    try {
      localStorage.setItem("ms-site", spec.site);
      if (spec.title) localStorage.setItem("ms-site-title", spec.title);
    } catch (e) { /* private mode — the link still works, just no shortcut */ }
    role = new URLSearchParams(location.search).get("role") || spec.defaultRole || "operator";
    applyTheme(spec.theme);
    document.getElementById("site-title").textContent = spec.title;
    setupBell();
    var tabs = document.getElementById("tabs");
    spec.pages.forEach(function (p, i) {
      if (!visibleTo(p)) return;
      pageIdx.push(i);
      var b = document.createElement("button"); b.textContent = p.name;
      b.addEventListener("click", function () { renderPage(i); }); tabs.appendChild(b);
    });
    renderPage(pageIdx[0] != null ? pageIdx[0] : 0);

    var opts = { reconnectPeriod: 2000 };
    if (token) { opts.username = "dashboard"; opts.password = token; }
    // a hub's LAN copy names its broker by path ("/mqtt"): the page's own host serves it
    var brokerUrl = spec.broker.charAt(0) === "/"
      ? (location.protocol === "https:" ? "wss://" : "ws://") + location.host + spec.broker
      : spec.broker;
    client = mqtt.connect(brokerUrl, opts);
    client.on("connect", function () { conn("on", "live"); subscribeAll(); });
    client.on("reconnect", function () { conn("off", "reconnecting…"); });
    client.on("close", function () { conn("off", "offline"); });
    client.on("message", function (topic, payload) {
      // $online is a bare "true"/"false", which parses to a boolean rather than an envelope
      var env; try { env = JSON.parse(payload.toString()); } catch (e) { return; }
      (byTopic[topic] || []).forEach(function (c) { c.update(env, topic); });
      watchers.forEach(function (w) { if (matches(w.pattern, topic)) w.card.meta(env); });
    });
  }).catch(function (e) {
    if (e && e.message === "unauthorized") return;   // needAccess() already explained it
    conn("off", "spec error"); console.error(e);
  });
})();
