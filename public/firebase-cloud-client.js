// firebase-cloud-client.js — Cổng Bản Quyền Tối Giản & Nhận Key Tự Động Qua Email Công Ty

(function () {
  const ENV = window.THODUNG_ENV || {};
  const BRIDGE_URL = (ENV.localBridgeUrl || "http://127.0.0.1:18936").replace(/\/+$/, "");
  const CLOUD_BASE = (ENV.cloudApiBase || "/api/cloud").replace(/\/+$/, "");

  const state = {
    cloudOnline: false,
    bridgeOnline: false,
    activated: false,
    licenseCode: "CHECKING",
    deviceCode: "HW-....",
    maskedKey: "",
    keyHash: "",
    errorBanner: "",
    gateView: "key_input", // "key_input" | "email_form" | "key_claimed"
    claimedEmail: "",
    claimedKey: "",
    alreadyClaimedBefore: false,
    appVersion: "0.1.7",
    releaseName: "OFFICIAL RELEASE V0.1.7",
  };

  const origFetch = window.fetch.bind(window);

  window.fetch = async function (input, init) {
    const urlStr = typeof input === "string" ? input : (input && input.url ? input.url : String(input));
    const opts = Object.assign({}, init || {});
    const headers = new Headers(opts.headers || {});

    if (urlStr.startsWith("/api/cloud")) {
      if (state.keyHash && !headers.has("X-License-Key-Hash")) {
        headers.set("X-License-Key-Hash", state.keyHash);
      }
      opts.headers = headers;
      return origFetch(CLOUD_BASE + urlStr.slice("/api/cloud".length), opts);
    }

    if (urlStr.startsWith("/api/")) {
      opts.headers = headers;
      try {
        const res = await origFetch(BRIDGE_URL + urlStr, opts);
        if (!state.bridgeOnline) {
          state.bridgeOnline = true;
          renderHeaderPills();
        }
        if (res.status === 403 && urlStr.startsWith("/api/run_")) {
          setTimeout(verifyMachineLicenseOnStartup, 100);
        }
        return res;
      } catch (err) {
        state.bridgeOnline = false;
        renderHeaderPills();
        throw err;
      }
    }

    return origFetch(input, init);
  };

  function formatLicenseInputValue(raw) {
    let clean = String(raw || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    if (clean.startsWith("TD")) {
      clean = clean.slice(2);
    }
    clean = clean.slice(0, 16);
    const groups = [];
    for (let i = 0; i < clean.length; i += 4) {
      groups.push(clean.slice(i, i + 4));
    }
    return groups.length > 0 ? "TD-" + groups.join("-") : "";
  }

  function mapShortError(code, fallback) {
    if (code === "KEY_NOT_FOUND") return "Key không đúng hoặc không tồn tại.";
    if (code === "KEY_ALREADY_USED" || code === "FINGERPRINT_MISMATCH") return "Key đã được gắn với máy khác.";
    if (code === "KEY_REVOKED") return "Key này đã bị Quản trị viên thu hồi.";
    if (code === "EMAIL_NOT_AUTHORIZED") return "Email không thuộc danh sách nhân sự công ty.";
    if (code === "ORG_POLICY_EMPTY") return "Admin chưa cấu hình tên miền / danh sách Email công ty.";
    const fb = String(fallback || "");
    const fbLow = fb.toLowerCase();
    if (code === "NETWORK_TIMEOUT" || fbLow.includes("timed out") || fbLow.includes("timeout")) {
      return "Máy chủ xác thực đang phản hồi chậm do đường truyền mạng. Vui lòng thử lại sau vài giây.";
    }
    if (fbLow.includes("127.0.0.1")) {
      return "Không kết nối được tới máy chủ xác thực Cloud. Vui lòng kiểm tra Internet và thử lại.";
    }
    return fb || "Thao tác không thành công.";
  }

  async function checkCloudAndBridgeHealth() {
    try {
      const cRes = await origFetch(`${CLOUD_BASE}/health`, { cache: "no-store" });
      state.cloudOnline = cRes.ok;
    } catch (_) {
      state.cloudOnline = false;
    }
    try {
      const bRes = await origFetch(`${BRIDGE_URL}/api/bridge_info`, { cache: "no-store" });
      if (bRes.ok) {
        const bj = await bRes.json();
        state.bridgeOnline = true;
        if (bj.device_code) state.deviceCode = bj.device_code;
        if (bj.version) state.appVersion = bj.version;
        if (bj.release_name) state.releaseName = bj.release_name;
      } else {
        state.bridgeOnline = false;
      }
    } catch (_) {
      state.bridgeOnline = false;
    }
    renderHeaderPills();
  }

  async function verifyMachineLicenseOnStartup() {
    await checkCloudAndBridgeHealth();
    if (!state.bridgeOnline) {
      state.activated = false;
      state.licenseCode = "BRIDGE_OFFLINE";
      state.errorBanner = "Chưa kết nối được dịch vụ nền trên máy.";
      updateLockGateVisibility();
      renderHeaderPills();
      return;
    }

    try {
      const res = await origFetch(`${BRIDGE_URL}/api/license_status`, { cache: "no-store" });
      const data = await res.json();
      if (data.device_code) state.deviceCode = data.device_code;
      state.maskedKey = data.masked_key || "";
      state.keyHash = data.key_hash || "";
      state.licenseCode = data.code || "";

      if (data.activated === true) {
        state.activated = true;
        state.errorBanner = "";
      } else {
        state.activated = false;
        if (data.code && data.code !== "UNACTIVATED") {
          state.errorBanner = mapShortError(data.code, data.error);
        } else {
          state.errorBanner = "";
        }
      }
    } catch (_) {
      state.activated = false;
      state.errorBanner = "Không thể kiểm tra bản quyền.";
    }

    updateLockGateVisibility();
    renderHeaderPills();
  }

  function injectSecurityDom() {
    const styleEl = document.createElement("style");
    styleEl.textContent = `
      .cloud-pill {
        display: inline-flex;
        align-items: center;
        gap: 5px;
        padding: 4px 10px;
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 0.6px;
        background: rgba(125, 226, 255, 0.03);
        border: 1px solid var(--gray-dark);
        border-radius: 4px;
        color: var(--gray-light);
        cursor: pointer;
        transition: all 0.16s ease;
      }
      .cloud-pill:hover { border-color: rgba(110, 238, 255, 0.55); color: var(--text-white); box-shadow: 0 0 12px rgba(77, 232, 255, 0.14); }
      .cloud-pill.ok { border-color: rgba(30, 242, 164, 0.45); color: var(--ok-hud); background: rgba(30, 242, 164, 0.06); }
      .cloud-pill.err { border-color: rgba(255, 77, 109, 0.55); color: var(--danger-hud); background: rgba(255, 77, 109, 0.06); }

      #tdLicenseGateOverlay {
        position: fixed;
        inset: 0;
        background: rgba(5, 9, 15, 0.92);
        backdrop-filter: blur(10px);
        z-index: 20000;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      #tdLicenseGateOverlay.unlocked { display: none !important; }

      .td-gate-box {
        width: 368px;
        max-width: 92vw;
        background: linear-gradient(180deg, rgba(12, 20, 30, 0.96) 0%, rgba(8, 13, 20, 0.98) 100%);
        border: 1px solid rgba(110, 228, 255, 0.28);
        border-radius: 8px;
        box-shadow: 0 14px 40px rgba(0, 0, 0, 0.68), 0 0 26px rgba(77, 232, 255, 0.08);
        padding: 22px 22px 18px;
        text-align: center;
      }
      .td-gate-title {
        font-size: 12.5px;
        font-weight: 600;
        letter-spacing: 1.8px;
        color: rgba(175, 242, 255, 0.92);
        text-transform: uppercase;
        margin-bottom: 14px;
      }
      .td-key-input {
        width: 100%;
        padding: 10px 12px;
        font-size: 13.5px;
        font-weight: 600;
        letter-spacing: 1.5px;
        text-align: center;
        color: var(--text-white);
        background: rgba(5, 10, 16, 0.85);
        border: 1px solid rgba(110, 228, 255, 0.18);
        border-radius: 5px;
        outline: none;
        margin-bottom: 10px;
        user-select: text !important;
        transition: border-color 0.15s ease, box-shadow 0.15s ease;
      }
      .td-key-input.email-mode {
        letter-spacing: 0.3px;
        font-weight: 500;
        font-size: 13px;
      }
      .td-key-input:focus { border-color: rgba(110, 238, 255, 0.62); box-shadow: 0 0 14px rgba(77, 232, 255, 0.14); }

      .td-gate-err {
        font-size: 11.5px;
        color: #ff7a90;
        margin-bottom: 10px;
        display: none;
      }
      .td-gate-err.show { display: block; }

      .td-gate-btn {
        width: 100%;
        padding: 10px 14px;
        font-size: 12px;
        font-weight: 600;
        letter-spacing: 1.6px;
        text-transform: uppercase;
        color: rgba(235, 252, 255, 0.96);
        background: linear-gradient(180deg, rgba(110, 224, 246, 0.22) 0%, rgba(52, 178, 208, 0.12) 100%);
        border: 1px solid rgba(130, 240, 255, 0.62);
        border-radius: 5px;
        box-shadow: 0 0 20px rgba(77, 232, 255, 0.16);
        cursor: pointer;
        transition: all 0.16s ease;
      }
      .td-gate-btn:hover { background: linear-gradient(180deg, rgba(125, 235, 255, 0.32) 0%, rgba(77, 212, 240, 0.18) 100%); border-color: rgba(175, 248, 255, 0.90); color: #fff; }
      .td-gate-btn:disabled { opacity: 0.55; cursor: wait; }

      .td-gate-link {
        display: inline-block;
        margin-top: 12px;
        font-size: 11.5px;
        color: var(--gray-light);
        background: none;
        border: none;
        cursor: pointer;
        text-decoration: none;
      }
      .td-gate-link:hover { color: var(--cyan-core); text-decoration: underline; }

      .td-claimed-key-box {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
        background: #060a0f;
        border: 1px solid rgba(0, 245, 155, 0.5);
        padding: 10px 12px;
        margin-bottom: 12px;
      }
      .td-claimed-code {
        font-size: 14px;
        font-weight: 800;
        letter-spacing: 1.4px;
        color: var(--ok-hud);
        user-select: text !important;
      }

      #tdLicenseInfoBackdrop {
        position: fixed;
        inset: 0;
        background: rgba(3, 6, 10, 0.75);
        display: none;
        align-items: center;
        justify-content: center;
        z-index: 15000;
      }
      #tdLicenseInfoBackdrop.open { display: flex; }
      .td-info-modal {
        width: 340px;
        max-width: 92vw;
        background: #0c131c;
        border: 1px solid var(--cyan-border);
        padding: 16px 18px;
      }
      .td-mini-act {
        padding: 5px 9px;
        font-size: 10.5px;
        font-weight: 700;
        background: rgba(0, 240, 255, 0.1);
        border: 1px solid var(--cyan-border);
        color: var(--cyan-core);
        cursor: pointer;
      }
      .td-mini-act.danger {
        background: rgba(255, 59, 92, 0.1);
        border-color: var(--danger-hud);
        color: var(--danger-hud);
      }

      #tdOtaUpdateOverlay {
        position: fixed;
        inset: 0;
        background: rgba(5, 8, 12, 0.88);
        backdrop-filter: blur(6px);
        z-index: 25000;
        display: none;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      #tdOtaUpdateOverlay.open { display: flex; }
    `;
    document.head.appendChild(styleEl);

    const headerTele = document.querySelector(".header-telemetry");
    if (headerTele) {
      const badgeStudio = headerTele.querySelector(".hud-pill");
      if (badgeStudio) badgeStudio.textContent = "CAPCUT CLOUD";
      const strip = document.createElement("div");
      strip.style.display = "inline-flex";
      strip.style.gap = "6px";
      strip.innerHTML = `<span class="cloud-pill" id="pillHwLicense" onclick="window.openTdLicenseModal()">KEY: ...</span>`;
      headerTele.insertBefore(strip, headerTele.firstChild);
    }

    const gate = document.createElement("div");
    gate.id = "tdLicenseGateOverlay";
    gate.innerHTML = `
      <div class="td-gate-box">
        <div id="tdViewKeyInput">
          <div class="td-gate-title">KÍCH HOẠT BẢN QUYỀN</div>
          <input
            id="gateKeyInput"
            class="td-key-input"
            type="text"
            autocomplete="off"
            spellcheck="false"
            placeholder="TD-XXXX-XXXX-XXXX-XXXX"
          />
          <div class="td-gate-err" id="gateErrorBox"></div>
          <button id="gateActivateBtn" class="td-gate-btn" onclick="window.submitTdLicenseKey()">
            KÍCH HOẠT
          </button>
          <button type="button" class="td-gate-link" onclick="window.startCompanyEmailClaim()">
            Nhận mã Key qua Email công ty →
          </button>
        </div>

        <div id="tdViewEmailForm" style="display:none;">
          <div class="td-gate-title">XÁC NHẬN EMAIL CÔNG TY</div>
          <input
            id="gateCompanyEmailInput"
            class="td-key-input email-mode"
            type="email"
            autocomplete="email"
            spellcheck="false"
            placeholder="ten.nhanvien@congty.vn"
          />
          <div class="td-gate-err" id="emailErrorBox"></div>
          <button id="gateClaimEmailBtn" class="td-gate-btn" onclick="window.submitCompanyEmailClaim()">
            NHẬN MÃ KEY
          </button>
          <button type="button" class="td-gate-link" onclick="window.switchGateView('key_input')">
            ← Quay lại nhập Key
          </button>
        </div>

        <div id="tdViewKeyClaimed" style="display:none;">
          <div class="td-gate-title">MÃ KEY CỦA BẠN</div>
          <div id="claimedEmailLabel" style="font-size:11.5px;color:var(--gray-light);margin-bottom:10px;"></div>
          <div class="td-claimed-key-box">
            <span id="claimedKeyDisplay" class="td-claimed-code">TD-....</span>
            <button type="button" class="td-mini-act" id="btnCopyClaimedKey" onclick="window.copyClaimedKey()">COPY</button>
          </div>
          <button type="button" class="td-gate-btn" onclick="window.fillAndActivateClaimedKey()">
            ĐIỀN & KÍCH HOẠT NGAY
          </button>
          <button type="button" class="td-gate-link" onclick="window.onlyFillClaimedKey()">
            Điền vào ô nhập Key
          </button>
        </div>
      </div>
    `;
    document.body.appendChild(gate);

    const inp = document.getElementById("gateKeyInput");
    if (inp) {
      inp.addEventListener("input", () => {
        const formatted = formatLicenseInputValue(inp.value);
        if (inp.value !== formatted) inp.value = formatted;
      });
      inp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") window.submitTdLicenseKey();
      });
    }

    const emInp = document.getElementById("gateCompanyEmailInput");
    if (emInp) {
      emInp.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") window.submitCompanyEmailClaim();
      });
    }

    const infoModal = document.createElement("div");
    infoModal.id = "tdLicenseInfoBackdrop";
    infoModal.innerHTML = `
      <div class="td-info-modal" onclick="event.stopPropagation()">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
          <strong style="color:var(--cyan-core);font-size:12px;letter-spacing:1px;">BẢN QUYỀN</strong>
          <button class="td-mini-act" onclick="window.closeTdLicenseModal()">✕</button>
        </div>
        <div id="tdLicenseInfoBody" style="font-size:11.5px;line-height:1.75;color:var(--text-white);"></div>
      </div>
    `;
    infoModal.addEventListener("click", () => window.closeTdLicenseModal());
    document.body.appendChild(infoModal);

    const otaModal = document.createElement("div");
    otaModal.id = "tdOtaUpdateOverlay";
    otaModal.innerHTML = `
      <div class="td-gate-box" style="width:380px;">
        <div class="td-gate-title" id="otaTitleText">CẬP NHẬT PHIÊN BẢN MỚI</div>
        <div id="otaVerSub" style="font-size:11.5px;color:var(--ok-hud);font-weight:700;margin-bottom:8px;"></div>
        <div id="otaReleaseNotes" style="font-size:11.5px;color:var(--gray-light);text-align:left;background:#060a0f;border:1px solid var(--gray-dark);padding:9px 11px;margin-bottom:12px;max-height:130px;overflow-y:auto;white-space:pre-line;display:none;"></div>
        <div class="td-gate-err" id="otaErrorBox"></div>
        <button id="otaApplyBtn" class="td-gate-btn" onclick="window.applyTdOtaUpdate()">
          CẬP NHẬT NGAY
        </button>
        <button type="button" id="otaSkipBtn" class="td-gate-link" onclick="window.dismissTdOtaModal()">
          Để sau
        </button>
      </div>
    `;
    document.body.appendChild(otaModal);
  }

  window.switchGateView = function (viewName) {
    state.gateView = viewName;
    const vKey = document.getElementById("tdViewKeyInput");
    const vEm = document.getElementById("tdViewEmailForm");
    const vCl = document.getElementById("tdViewKeyClaimed");
    if (vKey) vKey.style.display = viewName === "key_input" ? "block" : "none";
    if (vEm) vEm.style.display = viewName === "email_form" ? "block" : "none";
    if (vCl) vCl.style.display = viewName === "key_claimed" ? "block" : "none";
  };

  function updateLockGateVisibility() {
    const gate = document.getElementById("tdLicenseGateOverlay");
    const errEl = document.getElementById("gateErrorBox");
    if (!gate) return;

    if (state.activated) {
      gate.classList.add("unlocked");
    } else {
      gate.classList.remove("unlocked");
      window.switchGateView(state.gateView);
      if (errEl) {
        if (state.errorBanner) {
          errEl.textContent = state.errorBanner;
          errEl.classList.add("show");
        } else {
          errEl.textContent = "";
          errEl.classList.remove("show");
        }
      }
    }
  }

  function renderHeaderPills() {
    const pLic = document.getElementById("pillHwLicense");
    if (!pLic) return;
    if (state.activated && state.cloudOnline && state.bridgeOnline) {
      pLic.className = "cloud-pill ok";
      pLic.textContent = "● ĐÃ KÍCH HOẠT";
    } else if (state.activated) {
      pLic.className = "cloud-pill err";
      pLic.textContent = "● MẤT KẾT NỐI";
    } else {
      pLic.className = "cloud-pill err";
      pLic.textContent = "● CHƯA KÍCH HOẠT";
    }
  }

  function showClaimedKeyDialog(data) {
    state.claimedEmail = data.email || "";
    state.claimedKey = data.licenseKey || "";
    state.alreadyClaimedBefore = Boolean(data.alreadyClaimed);

    const lbl = document.getElementById("claimedEmailLabel");
    const kDisp = document.getElementById("claimedKeyDisplay");
    if (lbl) lbl.textContent = state.claimedEmail;
    if (kDisp) kDisp.textContent = state.claimedKey;
    window.switchGateView("key_claimed");
  }

  window.startCompanyEmailClaim = async function () {
    state.errorBanner = "";
    updateLockGateVisibility();

    const emErr = document.getElementById("emailErrorBox");
    if (emErr) {
      emErr.textContent = "";
      emErr.classList.remove("show");
    }
    window.switchGateView("email_form");
    const emInp = document.getElementById("gateCompanyEmailInput");
    if (emInp) setTimeout(() => emInp.focus(), 50);
  };

  window.submitCompanyEmailClaim = async function () {
    const emInp = document.getElementById("gateCompanyEmailInput");
    const emBtn = document.getElementById("gateClaimEmailBtn");
    const emErr = document.getElementById("emailErrorBox");
    const emailVal = (emInp ? emInp.value : "").trim();

    if (!emailVal || !emailVal.includes("@")) {
      if (emErr) {
        emErr.textContent = "Vui lòng nhập đúng Email công ty.";
        emErr.classList.add("show");
      }
      return;
    }

    if (emBtn) {
      emBtn.disabled = true;
      emBtn.textContent = "ĐANG XÁC NHẬN...";
    }
    try {
      const res = await origFetch(`${CLOUD_BASE}/license/claim_by_email`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: emailVal }),
      });
      const data = await res.json();
      if (res.ok && data.ok && data.licenseKey) {
        showClaimedKeyDialog(data);
      } else if (emErr) {
        emErr.textContent = mapShortError(data.code, data.error);
        emErr.classList.add("show");
      }
    } catch (_) {
      if (emErr) {
        emErr.textContent = "Không kết nối được máy chủ cấp phát Key.";
        emErr.classList.add("show");
      }
    } finally {
      if (emBtn) {
        emBtn.disabled = false;
        emBtn.textContent = "NHẬN MÃ KEY";
      }
    }
  };

  window.copyClaimedKey = async function () {
    if (!state.claimedKey) return;
    try {
      await navigator.clipboard.writeText(state.claimedKey);
      const b = document.getElementById("btnCopyClaimedKey");
      if (b) {
        b.textContent = "ĐÃ COPY";
        setTimeout(() => { b.textContent = "COPY"; }, 1500);
      }
    } catch (_) { }
  };

  window.onlyFillClaimedKey = function () {
    const inp = document.getElementById("gateKeyInput");
    if (inp && state.claimedKey) inp.value = state.claimedKey;
    state.errorBanner = "";
    window.switchGateView("key_input");
    updateLockGateVisibility();
  };

  window.fillAndActivateClaimedKey = async function () {
    const inp = document.getElementById("gateKeyInput");
    if (inp && state.claimedKey) inp.value = state.claimedKey;
    state.errorBanner = "";
    window.switchGateView("key_input");
    await window.submitTdLicenseKey();
  };

  window.submitTdLicenseKey = async function () {
    const inp = document.getElementById("gateKeyInput");
    const btn = document.getElementById("gateActivateBtn");
    const errEl = document.getElementById("gateErrorBox");
    const rawKey = (inp ? inp.value : "").trim();

    if (!rawKey) {
      if (errEl) {
        errEl.textContent = "Vui lòng nhập mã key.";
        errEl.classList.add("show");
      }
      return;
    }

    if (btn) {
      btn.disabled = true;
      btn.textContent = "ĐANG KIỂM TRA...";
    }
    try {
      const res = await origFetch(`${BRIDGE_URL}/api/license_activate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key: rawKey }),
      });
      const data = await res.json();
      if (res.ok && data.ok && data.activated) {
        state.activated = true;
        state.maskedKey = data.masked_key || "";
        state.keyHash = data.key_hash || "";
        state.deviceCode = data.device_code || state.deviceCode;
        state.errorBanner = "";
        if (inp) inp.value = "";
        updateLockGateVisibility();
        renderHeaderPills();
        if (typeof window.syncOpenCapcutTimeline === "function") {
          window.syncOpenCapcutTimeline(false);
        }
      } else {
        state.activated = false;
        state.errorBanner = mapShortError(data.code, data.error);
        updateLockGateVisibility();
      }
    } catch (_) {
      state.errorBanner = "Lỗi kết nối máy chủ xác thực.";
      updateLockGateVisibility();
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "KÍCH HOẠT";
      }
    }
  };

  window.openTdLicenseModal = function () {
    const body = document.getElementById("tdLicenseInfoBody");
    const bd = document.getElementById("tdLicenseInfoBackdrop");
    if (!body || !bd) return;
    body.innerHTML = `
      <div>Phiên bản: <strong style="color:var(--cyan-core);">v${state.appVersion}</strong> <span style="color:var(--gray-light);font-size:10.5px;">(${state.releaseName})</span></div>
      <div>Trạng thái: <strong style="color:${state.activated ? "var(--ok-hud)" : "var(--danger-hud)"};">
        ${state.activated ? "Đã kích hoạt" : "Chưa kích hoạt"}
      </strong></div>
      <div>Key: <strong>${state.maskedKey || "—"}</strong></div>
      <div>Mã thiết bị: <span style="color:var(--gray-light);">${state.deviceCode}</span></div>
      <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;">
        <button class="td-mini-act" onclick="window.manualCheckTdUpdate()">Kiểm tra cập nhật</button>
        <button class="td-mini-act danger" onclick="window.clearLocalTdVaultForTest()">Đổi key</button>
      </div>
    `;
    bd.classList.add("open");
  };

  window.dismissTdOtaModal = function () {
    const el = document.getElementById("tdOtaUpdateOverlay");
    if (el) el.classList.remove("open");
  };

  async function checkAppOtaUpdateOnStartup(manual = false, allowRetry = true) {
    try {
      const res = await origFetch(`${BRIDGE_URL}/api/update_check?force=1`, { cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (data.currentVersion) state.appVersion = data.currentVersion;
      if (data.releaseName) state.releaseName = data.releaseName;
      if (data.hasUpdate) {
        const modal = document.getElementById("tdOtaUpdateOverlay");
        const sub = document.getElementById("otaVerSub");
        const notes = document.getElementById("otaReleaseNotes");
        const skipBtn = document.getElementById("otaSkipBtn");
        const errBox = document.getElementById("otaErrorBox");
        if (errBox) { errBox.textContent = ""; errBox.classList.remove("show"); }
        if (sub) sub.textContent = `v${data.currentVersion}  →  v${data.latestVersion}`;
        if (notes) {
          if (data.releaseNotes) {
            notes.textContent = data.releaseNotes;
            notes.style.display = "block";
          } else {
            notes.style.display = "none";
          }
        }
        if (skipBtn) skipBtn.style.display = data.forceUpdate ? "none" : "inline-block";
        if (modal) modal.classList.add("open");
      } else if (data.warning && allowRetry && !manual) {
        setTimeout(() => checkAppOtaUpdateOnStartup(false, false), 8000);
      } else if (manual) {
        alert(`Bạn đang sử dụng phiên bản mới nhất (v${state.appVersion}).`);
      }
    } catch (_) {
      if (allowRetry && !manual) {
        setTimeout(() => checkAppOtaUpdateOnStartup(false, false), 8000);
      }
    }
  }

  window.manualCheckTdUpdate = async function () {
    window.closeTdLicenseModal();
    await checkAppOtaUpdateOnStartup(true);
  };

  window.applyTdOtaUpdate = async function () {
    const btn = document.getElementById("otaApplyBtn");
    const skipBtn = document.getElementById("otaSkipBtn");
    const errBox = document.getElementById("otaErrorBox");
    if (errBox) { errBox.textContent = ""; errBox.classList.remove("show"); }
    if (btn) {
      btn.disabled = true;
      btn.textContent = "ĐANG TẢI & CÀI ĐẶT...";
    }
    if (skipBtn) skipBtn.style.display = "none";
    try {
      const res = await origFetch(`${BRIDGE_URL}/api/apply_ota_update`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await res.json();
      if (res.ok && data.ok) {
        if (btn) btn.textContent = `ĐÃ CẬP NHẬT v${data.newVersion || ""}! ĐANG KHỞI ĐỘNG LẠI...`;
        // Đóng cửa sổ phiên bản cũ để nhường chỗ cho cửa sổ phiên bản mới (tránh tồn tại 2 window).
        // Nếu người dùng mở trên tab trình duyệt thường và trình duyệt chặn window.close(), tự reload bản mới sau 3.5s.
        setTimeout(() => {
          try { window.close(); } catch (_) { }
        }, 700);
        setTimeout(() => {
          const poll = setInterval(async () => {
            try {
              const r = await origFetch(`${BRIDGE_URL}/api/bridge_info`, { cache: "no-store" });
              if (r.ok) {
                clearInterval(poll);
                try { window.close(); } catch (_) { }
                window.location.replace(window.location.pathname + "?_ota=" + encodeURIComponent(data.newVersion || Date.now()));
              }
            } catch (_) { }
          }, 1200);
        }, 3500);
      } else {
        if (errBox) {
          errBox.textContent = data.error || "Không thể tải gói cập nhật.";
          errBox.classList.add("show");
        }
        if (btn) {
          btn.disabled = false;
          btn.textContent = "CẬP NHẬT NGAY";
        }
      }
    } catch (_) {
      if (errBox) {
        errBox.textContent = "Mất kết nối trong khi tải bản cập nhật.";
        errBox.classList.add("show");
      }
      if (btn) {
        btn.disabled = false;
        btn.textContent = "CẬP NHẬT NGAY";
      }
    }
  };

  window.closeTdLicenseModal = function () {
    const bd = document.getElementById("tdLicenseInfoBackdrop");
    if (bd) bd.classList.remove("open");
  };

  window.clearLocalTdVaultForTest = async function () {
    await origFetch(`${BRIDGE_URL}/api/license_reset_local`, { method: "POST", body: "{}" });
    window.closeTdLicenseModal();
    state.gateView = "key_input";
    await verifyMachineLicenseOnStartup();
  };

  document.addEventListener("DOMContentLoaded", async () => {
    injectSecurityDom();
    await verifyMachineLicenseOnStartup();
    setTimeout(() => checkAppOtaUpdateOnStartup(false), 2500);
    setInterval(checkCloudAndBridgeHealth, 20000);
  });
})();
