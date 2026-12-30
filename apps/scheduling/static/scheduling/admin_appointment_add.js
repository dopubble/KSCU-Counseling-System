/*
 * 예약 추가 화면에서만 사례의 상담사·내담자·대면 장소·상담방식을 입력칸에 채운다.
 * 저장은 기존 폼 제출을 그대로 사용한다.
 */
(function () {
    const script = document.currentScript;
    if (!script || script.dataset.page !== "add") {
        return;
    }
    const defaultsUrl = script.dataset.defaultsUrl || "";
    const form = document.getElementById("appointment_form");
    const caseInput = document.getElementById("id_case");
    const counselorInput = document.getElementById("id_counselor");
    const clientInput = document.getElementById("id_client");
    const campusSelect = document.getElementById("id_in_person_campus");
    const sessionInput = document.getElementById("id_session_number");
    const methodInput = document.getElementById("id_counseling_method");
    const $ = window.django && window.django.jQuery;
    if (!defaultsUrl || !form || !caseInput || !counselorInput || !clientInput || !campusSelect || !$) {
        return;
    }

    const initialCampus = campusSelect.value;
    const campusRequiredMessage =
        "사례 정보를 불러오지 못했습니다. 상담 장소는 선택되지 않은 상태입니다. 상담사, 내담자, 상담 장소를 직접 확인하여 선택한 뒤 저장해 주세요.";
    let requestSerial = 0;
    let inFlight = false;
    let activeKey = "";
    let partiesStale = false;
    let campusChoiceRequired = false;
    let controller = null;
    const lockedButtons = new Set();

    function requestKey() {
        return [
            (caseInput.value || "").trim().toLowerCase(),
            sessionInput ? (sessionInput.value || "").trim() : "",
        ].join("|");
    }

    function sameId(left, right) {
        return String(left || "").trim().toLowerCase() === String(right || "").trim().toLowerCase();
    }

    function setSavingLocked(locked) {
        form.querySelectorAll('input[type="submit"], button[type="submit"]').forEach(function (button) {
            if (locked) {
                if (!button.disabled) {
                    lockedButtons.add(button);
                }
                button.disabled = true;
                return;
            }
            if (lockedButtons.has(button)) {
                button.disabled = false;
                lockedButtons.delete(button);
            }
        });
    }

    function errorBox() {
        let box = document.getElementById("appointment-add-defaults-error");
        if (box) {
            return box;
        }
        box = document.createElement("p");
        box.id = "appointment-add-defaults-error";
        box.className = "errornote";
        box.setAttribute("role", "alert");
        form.insertBefore(box, form.firstChild);
        return box;
    }

    function showError(message) {
        const box = errorBox();
        box.hidden = false;
        box.textContent = message;
    }

    function clearError() {
        const box = document.getElementById("appointment-add-defaults-error");
        if (!box) {
            return;
        }
        box.textContent = "";
        box.hidden = true;
    }

    function syncRawId(input, id, label) {
        input.value = id || "";
        const holder = input.parentElement;
        const strong = holder ? holder.querySelector("strong") : null;
        if (!input.value) {
            if (strong) {
                strong.remove();
            }
        } else if (holder) {
            const node = strong || document.createElement("strong");
            node.textContent = label || input.value;
            if (!strong) {
                const lookup = holder.querySelector(".related-lookup");
                if (lookup) {
                    lookup.insertAdjacentElement("afterend", node);
                } else {
                    holder.appendChild(node);
                }
            }
        }
        const wrap = input.closest(".related-widget-wrapper");
        if (!wrap) {
            return;
        }
        wrap.querySelectorAll("[data-href-template]").forEach(function (elm) {
            const template = elm.getAttribute("data-href-template");
            if (!template) {
                return;
            }
            if (input.value) {
                elm.setAttribute("href", template.replace("__fk__", input.value));
                elm.removeAttribute("aria-disabled");
            } else {
                elm.removeAttribute("href");
                elm.setAttribute("aria-disabled", "true");
            }
        });
    }

    function clearParties() {
        syncRawId(counselorInput, "", "");
        syncRawId(clientInput, "", "");
    }

    function partiesUntouched() {
        return !(counselorInput.value || "").trim() && !(clientInput.value || "").trim();
    }

    function clearCampus() {
        const empty = Array.from(campusSelect.options).find(function (option) {
            return option.value === "";
        });
        if (empty) {
            campusSelect.value = "";
            return;
        }
        campusSelect.selectedIndex = -1;
    }

    function applyCampus(value) {
        const match = Array.from(campusSelect.options).find(function (option) {
            return option.value === value;
        });
        if (!match) {
            clearCampus();
            return;
        }
        campusSelect.value = value;
    }

    function restoreManualCampus() {
        applyCampus(initialCampus);
    }

    function applyCounselingMethod(value) {
        if (!methodInput) {
            return;
        }
        methodInput.value = value || "";
    }

    function finish(serial) {
        if (serial !== requestSerial) {
            return;
        }
        inFlight = false;
        activeKey = "";
        setSavingLocked(false);
    }

    function failLookup(serial) {
        if (serial !== requestSerial) {
            return;
        }
        if (!partiesUntouched()) {
            partiesStale = false;
        }
        campusChoiceRequired = true;
        clearCampus();
        showError(campusRequiredMessage);
        finish(serial);
    }

    function applyPayload(serial, reason, payload) {
        if (serial !== requestSerial) {
            return;
        }
        const sessionValue = sessionInput ? (sessionInput.value || "").trim() : "";
        if (!sameId(caseInput.value, payload.case_id) || sessionValue !== String(payload.session_number || "")) {
            campusChoiceRequired = true;
            clearCampus();
            showError(campusRequiredMessage);
            finish(serial);
            return;
        }
        if (reason === "case" || (partiesStale && partiesUntouched())) {
            syncRawId(counselorInput, payload.counselor_id, payload.counselor_label);
            syncRawId(clientInput, payload.client_id, payload.client_label);
            partiesStale = false;
        }
        campusChoiceRequired = false;
        applyCampus(payload.in_person_campus || initialCampus);
        applyCounselingMethod(payload.counseling_method);
        clearError();
        finish(serial);
    }

    function loadDefaults(reason) {
        const caseId = (caseInput.value || "").trim();
        const sessionValue = sessionInput ? (sessionInput.value || "").trim() : "";
        if (!caseId) {
            requestSerial += 1;
            if (controller) {
                controller.abort();
                controller = null;
            }
            inFlight = false;
            activeKey = "";
            setSavingLocked(false);
            if (reason === "case") {
                partiesStale = false;
                campusChoiceRequired = false;
                clearParties();
                restoreManualCampus();
                applyCounselingMethod("");
                clearError();
            }
            return;
        }

        const key = requestKey();
        if (inFlight && key === activeKey) {
            return;
        }
        const serial = ++requestSerial;
        if (controller) {
            controller.abort();
        }
        controller = new AbortController();
        inFlight = true;
        activeKey = key;
        setSavingLocked(true);
        clearError();
        if (reason === "case") {
            partiesStale = true;
            clearParties();
        }
        clearCampus();

        const params = new URLSearchParams();
        params.set("case", caseId);
        if (sessionValue) {
            params.set("session_number", sessionValue);
        }
        fetch(defaultsUrl + "?" + params.toString(), {
            method: "GET",
            headers: { "X-Requested-With": "XMLHttpRequest" },
            credentials: "same-origin",
            signal: controller.signal,
            cache: "no-store",
        })
            .then(function (response) {
                const contentType = response.headers.get("content-type") || "";
                if (!response.ok || contentType.indexOf("application/json") === -1) {
                    throw new Error("lookup-failed");
                }
                return response.json();
            })
            .then(function (payload) {
                if (!payload || !payload.ok) {
                    failLookup(serial);
                    return;
                }
                applyPayload(serial, reason, payload);
            })
            .catch(function (error) {
                if (error && error.name === "AbortError") {
                    return;
                }
                failLookup(serial);
            });
    }

    form.addEventListener(
        "submit",
        function (event) {
            if (inFlight) {
                event.preventDefault();
                event.stopPropagation();
                return;
            }
            if (campusChoiceRequired && !(campusSelect.value || "").trim()) {
                event.preventDefault();
                event.stopPropagation();
                showError(campusRequiredMessage);
            }
        },
        true
    );

    $(caseInput).on("change", function () {
        loadDefaults("case");
    });
    if (sessionInput) {
        $(sessionInput).on("change", function () {
            loadDefaults("session");
        });
    }
    $(campusSelect).on("change", function () {
        if ((campusSelect.value || "").trim()) {
            campusChoiceRequired = false;
        }
    });
})();
