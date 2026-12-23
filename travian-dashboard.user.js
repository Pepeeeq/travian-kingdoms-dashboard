// ==UserScript==
// @name         Travian Kingdoms – lokální dashboard
// @namespace    local.travian.kingdoms.dashboard
// @version      1.4.2
// @description  Pasivně předává odpovědi Travian Kingdoms API lokálnímu dashboardu na localhostu.
// @author       Lokální dashboard
// @match        *://kingdoms.com/*
// @match        *://*.kingdoms.com/*
// @run-at       document-start
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      localhost
// @connect      127.0.0.1
// ==/UserScript==

(function () {
    "use strict";

    const INGEST_URL = "http://127.0.0.1:8000/ingest";
    const MAX_QUEUE_SIZE = 300;
    const POLL_DELAY_MS = 3000;
    const page = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
    const urlProperty = "__tkDashboardInterceptedUrl__";
    const methodProperty = "__tkDashboardRequestMethod__";
    const headersProperty = "__tkDashboardRequestHeaders__";
    const templateProperty = "__tkDashboardCacheTemplate__";
    const listenerProperty = "__tkDashboardListenerInstalled__";
    const queue = [];
    const ownVillageIds = new Set();
    const ownPlayerIds = new Set();
    const expansionBuildingSlots = new Map();
    const militaryBuildingSlots = new Map();

    let sending = false;
    let retryTimer = null;
    let retryDelay = 1000;
    let reportedOffline = false;
    let reportedOnline = false;
    let reportedDroppedPacket = false;
    let pollTemplate = null;
    let pollTemplateCoverage = 0;
    let lastPacketAt = Date.now();
    let lastPollAttempt = 0;
    let pollInFlight = false;
    let expansionPollInFlight = false;
    let lastExpansionPollAt = 0;
    let lastProductionDetailsAt = 0;
    let lastMilitaryPollAt = 0;

    function isObject(value) {
        return value !== null && typeof value === "object" && !Array.isArray(value);
    }

    function isLocalDashboard(url) {
        try {
            const parsed = new URL(url, page.location.href);
            return ["localhost", "127.0.0.1", "::1"].includes(parsed.hostname) && parsed.port === "8000";
        } catch (_) {
            return false;
        }
    }

    function shouldInspect(url, contentType) {
        try {
            const parsed = new URL(url, page.location.href);
            if (isLocalDashboard(parsed.href)) return false;
            const gameHost = /(^|\.)kingdoms\.com$/i.test(parsed.hostname);
            const sameOrigin = parsed.origin === page.location.origin;
            if (!gameHost && !sameOrigin) return false;
            if (/\/api(?:\/|$)/i.test(parsed.pathname)) return true;
            return /^(?:application\/(?:[\w.+-]+\+)?json|text\/json)\b/i.test(contentType || "");
        } catch (_) {
            return false;
        }
    }

    function parseJson(body) {
        if (isObject(body)) return body;
        if (typeof body !== "string" || !body.trim()) return null;
        try {
            let text = body.trim();
            if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1);
            if (text.startsWith(")]}'")) {
                const newline = text.indexOf("\n");
                text = newline >= 0 ? text.slice(newline + 1) : "";
            }
            const parsed = JSON.parse(text);
            return isObject(parsed) ? parsed : null;
        } catch (_) {
            return null;
        }
    }

    function normalizeCache(value) {
        if (Array.isArray(value)) {
            return value.filter(item => isObject(item) && typeof item.name === "string");
        }
        if (isObject(value)) {
            return Object.entries(value)
                .filter(([, data]) => data !== undefined)
                .map(([name, data]) => ({ name, data }));
        }
        return [];
    }

    function hasContent(value) {
        if (value === undefined || value === null) return false;
        if (Array.isArray(value)) return value.length > 0;
        if (isObject(value)) return Object.keys(value).length > 0;
        return true;
    }

    function gameRulesMetadata() {
        const config = page.Travian && isObject(page.Travian.Config) ? page.Travian.Config : null;
        if (!config) return null;
        const canFinish = {};
        if (isObject(config.buildingConfig)) {
            for (const [buildingType, building] of Object.entries(config.buildingConfig)) {
                if (isObject(building) && typeof building.canFinishInstantly === "boolean") {
                    canFinish[buildingType] = building.canFinishInstantly;
                }
            }
        }
        const finishNow = isObject(config.PremiumFeatures) && isObject(config.PremiumFeatures.finishNow)
            ? config.PremiumFeatures.finishNow : {};
        const timeFree = Number(finishNow.timeFree);
        return {
            can_finish_instantly: canFinish,
            time_free: Number.isFinite(timeFree) && timeFree > 0 ? timeFree : 300
        };
    }

    function buildPacket(url, parsed) {
        if (!isObject(parsed)) return null;

        const gameRules = gameRulesMetadata();
        const ownCache = normalizeCache(parsed.cache);
        const nestedCache = isObject(parsed.response) ? normalizeCache(parsed.response.cache) : [];
        const cache = ownCache.length ? ownCache : nestedCache;

        let response;
        if (Object.prototype.hasOwnProperty.call(parsed, "response")) {
            response = parsed.response;
        } else if (!Object.prototype.hasOwnProperty.call(parsed, "cache")) {
            response = parsed;
        } else {
            const additionalData = { ...parsed };
            delete additionalData.cache;
            if (hasContent(additionalData)) response = additionalData;
        }

        if (!cache.length && !hasContent(response)) return null;

        const updatedKeys = cache.map(item => item.name);
        return {
            timestamp: Math.floor(Date.now() / 1000),
            url: String(url),
            updatedKeys,
            payload: {
                cache,
                ...(gameRules ? { game_rules: gameRules } : {}),
                ...(typeof parsed.controller === "string" ? { controller: parsed.controller } : {}),
                ...(typeof parsed.action === "string" ? { action: parsed.action } : {}),
                ...(isObject(parsed.params) ? { params: parsed.params } : {}),
                ...(hasContent(response) ? { response } : {})
            }
        };
    }

    function postPacket(packet) {
        return new Promise((resolve, reject) => {
            GM_xmlhttpRequest({
                method: "POST",
                url: INGEST_URL,
                headers: {
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                },
                data: JSON.stringify(packet),
                timeout: 7000,
                onload(response) {
                    if (response.status >= 200 && response.status < 300) resolve(response);
                    else reject(new Error(`Dashboard odpověděl stavem ${response.status}`));
                },
                onerror() { reject(new Error("Dashboard není dostupný")); },
                ontimeout() { reject(new Error("Dashboard neodpověděl včas")); }
            });
        });
    }

    function scheduleRetry() {
        if (retryTimer !== null) return;
        retryTimer = setTimeout(() => {
            retryTimer = null;
            processQueue();
        }, retryDelay);
        retryDelay = Math.min(retryDelay * 2, 15000);
    }

    async function processQueue() {
        if (sending) return;
        sending = true;
        try {
            while (queue.length) {
                const packet = queue[0];
                try {
                    await postPacket(packet);
                    queue.shift();
                    retryDelay = 1000;
                    reportedOffline = false;
                    if (!reportedOnline) {
                        reportedOnline = true;
                        console.info("[TK dashboard] Spojení s lokálním dashboardem bylo navázáno.");
                    }
                } catch (error) {
                    if (!reportedOffline) {
                        reportedOffline = true;
                        console.warn("[TK dashboard] Data se zatím nepodařilo odeslat. Skript je bude opakovaně zkoušet.", error);
                    }
                    scheduleRetry();
                    return;
                }
            }
        } finally {
            sending = false;
        }
    }

    function enqueue(packet) {
        if (queue.length >= MAX_QUEUE_SIZE) {
            queue.shift();
            if (!reportedDroppedPacket) {
                reportedDroppedPacket = true;
                console.warn("[TK dashboard] Fronta je plná; nejstarší pakety budou zahazovány, dokud server nebude dostupný.");
            }
        }
        queue.push(packet);
        processQueue();
    }

    function copyHeaders(headers) {
        const result = {};
        if (!headers) return result;
        if (typeof headers.entries === "function") {
            for (const [name, value] of headers.entries()) result[name] = value;
        } else if (Array.isArray(headers)) {
            for (const [name, value] of headers) result[name] = value;
        } else if (isObject(headers)) {
            for (const [name, value] of Object.entries(headers)) result[name] = String(value);
        }
        return result;
    }

    function safeCacheGetTemplate(url, method, body, headers, credentials) {
        if (typeof body !== "string" || !body.trim()) return null;
        try {
            const parsed = JSON.parse(body);
            const operations = Array.isArray(parsed) ? parsed : [parsed];
            const isReadOnly = operations.length > 0 && operations.every(operation =>
                isObject(operation)
                && String(operation.controller || "").toLowerCase() === "cache"
                && String(operation.action || "").toLowerCase() === "get"
            );
            if (!isReadOnly) return null;
            const upperMethod = String(method || "POST").toUpperCase();
            return {
                url: String(url),
                method: upperMethod,
                headers: copyHeaders(headers),
                body: ["GET", "HEAD"].includes(upperMethod) ? undefined : body,
                credentials: credentials || "include"
            };
        } catch (_) {
            return null;
        }
    }

    function considerPollTemplate(template, packet) {
        if (!template || !packet) return;
        const coverage = packet.updatedKeys.length;
        if (coverage >= pollTemplateCoverage) {
            pollTemplate = template;
            pollTemplateCoverage = coverage;
        }
    }

    function rememberOwnVillages(cache) {
        const discovered = new Set();
        const collection = cache.find(item => item.name === "Collection:Village:own" && isObject(item.data));
        if (!collection || Number(collection.data.operation) !== 1) return false;
        function visit(items, depth) {
            if (depth > 8 || !Array.isArray(items)) return;
            for (const item of items) {
                if (!isObject(item)) continue;
                const data = isObject(item.data) ? item.data : {};
                const match = /^Village:(\d+)$/.exec(item.name || "");
                if (match) {
                    discovered.add(match[1]);
                    const playerId = String(data.playerId || "");
                    if (/^\d+$/.test(playerId)) ownPlayerIds.add(playerId);
                }
                visit(data.cache, depth + 1);
            }
        }
        visit(collection.data.cache, 0);
        if (!discovered.size) return false;
        const changed = discovered.size !== ownVillageIds.size
            || [...discovered].some(id => !ownVillageIds.has(id));
        if (changed) {
            ownVillageIds.clear();
            for (const id of discovered) ownVillageIds.add(id);
        }
        return changed;
    }

    function rememberExpansionBuildings(cache) {
        const discovered = new Map();
        function visit(items, depth) {
            if (depth > 10 || !Array.isArray(items)) return;
            for (const item of items) {
                if (!isObject(item) || !isObject(item.data)) continue;
                const data = item.data;
                const buildingType = String(data.buildingType || "");
                const villageId = String(data.villageId || "");
                if (/^Building:/.test(item.name || "") && ["25", "26"].includes(buildingType) && ownVillageIds.has(villageId)) {
                    discovered.set(villageId, String(data.locationId || ""));
                }
                if (/^Building:/.test(item.name || "") && ["19", "20", "21", "29", "30"].includes(buildingType) && ownVillageIds.has(villageId)) {
                    if (!militaryBuildingSlots.has(villageId)) militaryBuildingSlots.set(villageId, new Set());
                    militaryBuildingSlots.get(villageId).add(String(data.locationId || ""));
                }
                visit(data.cache, depth + 1);
            }
        }
        visit(cache, 0);
        for (const [villageId, locationId] of discovered) expansionBuildingSlots.set(villageId, locationId);
    }

    function fullPollBody(template) {
        if (!ownVillageIds.size) return template.body;
        try {
            const parsed = JSON.parse(template.body);
            if (!isObject(parsed) || !isObject(parsed.params) || !Array.isArray(parsed.params.names)) {
                return template.body;
            }
            const names = new Set([...parsed.params.names, "Collection:Village:own", "Collection:HeroItem:own"]);
            for (const playerId of ownPlayerIds) names.add(`Player:${playerId}`);
            for (const id of ownVillageIds) {
                names.add(`Village:${id}`);
                names.add(`Merchants:${id}`);
                names.add(`BuildingQueue:${id}`);
                names.add(`Collection:Building:${id}`);
                names.add(`CelebrationQueue:${id}`);
                names.add(`Research:${id}`);
                names.add(`UnitQueue:${id}`);
                names.add(`Collection:Troops:moving:${id}`);
                names.add(`Collection:Troops:stationary:${id}`);
                names.add(`Collection:Troops:elsewhere:${id}`);
                names.add(`Collection:TroopsMovementInfo:attackVillage:${id}`);
            }
            parsed.params.names = [...names];
            return JSON.stringify(parsed);
        } catch (_) {
            return template.body;
        }
    }

    async function pollGameCache() {
        const now = Date.now();
        if (!pollTemplate || pollInFlight) return;
        if (now - lastPacketAt < POLL_DELAY_MS || now - lastPollAttempt < POLL_DELAY_MS) return;
        pollInFlight = true;
        lastPollAttempt = now;
        try {
            const response = await page.fetch(pollTemplate.url, {
                method: pollTemplate.method,
                headers: pollTemplate.headers,
                body: fullPollBody(pollTemplate),
                credentials: pollTemplate.credentials
            });
            if (!response.ok) console.warn("[TK dashboard] Automatická obnova cache skončila stavem", response.status);
            else await pollSupplementalData();
        } catch (error) {
            console.warn("[TK dashboard] Automatická obnova cache se nezdařila.", error);
        } finally {
            pollInFlight = false;
        }
    }

    async function gameReadRequest(controller, action, params) {
        const response = await page.fetch(pollTemplate.url, {
            method: pollTemplate.method,
            headers: pollTemplate.headers,
            body: JSON.stringify({ controller, action, params }),
            credentials: pollTemplate.credentials
        });
        if (!response.ok) console.warn(`[TK dashboard] Read-only dotaz ${controller}/${action} skončil stavem ${response.status}`);
        return response.ok;
    }

    async function pollSupplementalData() {
        const now = Date.now();
        if (expansionPollInFlight || now - lastExpansionPollAt < 60000) return;
        expansionPollInFlight = true;
        lastExpansionPollAt = now;
        try {
            for (const [villageId, locationId] of expansionBuildingSlots) {
                if (!ownVillageIds.has(villageId)) continue;
                try {
                    await gameReadRequest("building", "getCpData", { villageId });
                    await gameReadRequest("building", "getRecruitList", { villageId, locationId });
                } catch (error) {
                    console.warn("[TK dashboard] Doplňková expanzní data se nepodařilo načíst.", error);
                }
            }
            if (now - lastMilitaryPollAt >= 900000) {
                lastMilitaryPollAt = now;
                for (const [villageId, locationIds] of militaryBuildingSlots) {
                    if (!ownVillageIds.has(villageId)) continue;
                    for (const locationId of locationIds) {
                        try { await gameReadRequest("building", "getRecruitList", { villageId, locationId }); }
                        catch (error) { console.warn("[TK dashboard] Vojenská výcviková data se nepodařilo načíst.", error); }
                    }
                }
            }
            if (now - lastProductionDetailsAt >= 900000) {
                lastProductionDetailsAt = now;
                for (const villageId of ownVillageIds) {
                    try { await gameReadRequest("village", "getProductionDetails", { villageId }); }
                    catch (error) { console.warn("[TK dashboard] Detail produkce se nepodařilo načíst.", error); }
                }
                try { await gameReadRequest("hero", "getValuePoints", null); }
                catch (error) { console.warn("[TK dashboard] Pravidla produkce hrdiny se nepodařilo načíst.", error); }
            }
        } finally {
            expansionPollInFlight = false;
        }
    }

    function inspectBody(url, body, requestTemplate) {
        if (isLocalDashboard(url)) return;
        const parsed = parseJson(body);
        if (!parsed) return;
        const packet = buildPacket(url, parsed);
        if (packet) {
            const villagesChanged = rememberOwnVillages(packet.payload.cache);
            rememberExpansionBuildings(packet.payload.cache);
            lastPacketAt = Date.now();
            considerPollTemplate(requestTemplate, packet);
            enqueue(packet);
            if (villagesChanged && pollTemplate) {
                lastPacketAt = 0;
                lastPollAttempt = 0;
                pollGameCache();
            }
        }
    }

    function installFetchHook() {
        const originalFetch = page.fetch;
        if (typeof originalFetch !== "function" || originalFetch.__tkDashboardHook) return;

        const hookedFetch = function (...args) {
            const input = args[0];
            const url = input && typeof input === "object" && "url" in input
                ? String(input.url)
                : String(input || page.location.href);
            const init = isObject(args[1]) ? args[1] : {};
            const requestTemplate = safeCacheGetTemplate(
                url,
                init.method || (input && input.method) || "GET",
                init.body,
                init.headers || (input && input.headers),
                init.credentials || "include"
            );

            return originalFetch.apply(this, args).then(response => {
                try {
                    const contentType = response.headers.get("content-type") || "";
                    if (response.ok && shouldInspect(url, contentType)) {
                        response.clone().text()
                            .then(body => inspectBody(url, body, requestTemplate))
                            .catch(() => {});
                    }
                } catch (_) {
                    // Původní odpověď hry se nesmí ovlivnit ani při chybě interceptoru.
                }
                return response;
            });
        };

        Object.defineProperty(hookedFetch, "__tkDashboardHook", { value: true });
        page.fetch = hookedFetch;
    }

    function installXhrHook() {
        const xhrPrototype = page.XMLHttpRequest && page.XMLHttpRequest.prototype;
        if (!xhrPrototype || xhrPrototype.open.__tkDashboardHook) return;

        const originalOpen = xhrPrototype.open;
        const originalSend = xhrPrototype.send;
        const originalSetRequestHeader = xhrPrototype.setRequestHeader;

        const hookedOpen = function (method, url) {
            this[urlProperty] = String(url || page.location.href);
            this[methodProperty] = String(method || "GET").toUpperCase();
            this[headersProperty] = {};
            this[templateProperty] = null;
            this[listenerProperty] = false;
            return originalOpen.apply(this, arguments);
        };
        Object.defineProperty(hookedOpen, "__tkDashboardHook", { value: true });

        xhrPrototype.open = hookedOpen;
        xhrPrototype.setRequestHeader = function (name, value) {
            if (!this[headersProperty]) this[headersProperty] = {};
            this[headersProperty][name] = String(value);
            return originalSetRequestHeader.apply(this, arguments);
        };
        xhrPrototype.send = function (...args) {
            this[templateProperty] = safeCacheGetTemplate(
                this[urlProperty] || this.responseURL,
                this[methodProperty],
                args[0],
                this[headersProperty],
                this.withCredentials ? "include" : "same-origin"
            );
            if (!this[listenerProperty]) {
                this[listenerProperty] = true;
                this.addEventListener("loadend", function () {
                    try {
                        if (this.status < 200 || this.status >= 300) return;
                        const url = this[urlProperty] || this.responseURL;
                        const contentType = this.getResponseHeader("content-type") || "";
                        if (!shouldInspect(url, contentType)) return;

                        if (this.responseType === "json") {
                            inspectBody(url, this.response, this[templateProperty]);
                        } else if (!this.responseType || this.responseType === "text") {
                            inspectBody(url, this.responseText, this[templateProperty]);
                        } else if (this.responseType === "blob" && this.response && typeof this.response.text === "function") {
                            this.response.text().then(body => inspectBody(url, body, this[templateProperty])).catch(() => {});
                        } else if (this.responseType === "arraybuffer" && this.response) {
                            const body = new TextDecoder().decode(this.response);
                            inspectBody(url, body, this[templateProperty]);
                        }
                    } catch (_) {
                        // Chyba čtení kopie odpovědi nesmí narušit hru.
                    }
                });
            }
            return originalSend.apply(this, args);
        };
    }

    try {
        installFetchHook();
    } catch (error) {
        console.warn("[TK dashboard] Fetch interceptor se nepodařilo nainstalovat.", error);
    }
    try {
        installXhrHook();
    } catch (error) {
        console.warn("[TK dashboard] XHR interceptor se nepodařilo nainstalovat.", error);
    }
    // Read-only cache:get obnova každé 3 sekundy i bez obnovení herní stránky.
    setInterval(pollGameCache, 1000);
    console.info("[TK dashboard] Interceptor je aktivní. Lokální server: " + INGEST_URL);
})();
