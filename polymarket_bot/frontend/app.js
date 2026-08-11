// ==========================================================================
// POLYMARKET BOT CLIENT-SIDE JAVASCRIPT
// ==========================================================================

// Global state variables
let socket = null;
let selectedTokenId = null; // synced from the backend's actual (auto-rolled) token once running
let selectedAsset = "btc";
let selectedOutcomeName = "Up";
let isBotRunning = false;
let executionMode = "dry_run"; // "dry_run" or "live"
let orderbookPollInterval = null;

// DOM Elements
const wsStatus = document.getElementById("ws-status");
const botStatusIndicator = document.getElementById("bot-status-indicator");
const walletAddressDisplay = document.getElementById("wallet-address-display");
const btnDryRun = document.getElementById("btn-dry-run");
const btnLive = document.getElementById("btn-live");
const selectAsset = document.getElementById("select-asset");
const btnOutcomeUp = document.getElementById("btn-outcome-up");
const btnOutcomeDown = document.getElementById("btn-outcome-down");
const selectStrategy = document.getElementById("select-strategy");
const selectedMarketInfo = document.getElementById("selected-market-info");
const bannerQuestion = document.getElementById("banner-question-text");
const bannerOutcomeGroup = document.getElementById("banner-outcome-group");
const inputOrderSize = document.getElementById("input-order-size");
const inputSpread = document.getElementById("input-spread");
const btnBotToggle = document.getElementById("btn-bot-toggle");
const activeTokenDisplay = document.getElementById("active-token-display");
const midPriceDisplay = document.getElementById("mid-price-display");
const spreadValueDisplay = document.getElementById("spread-value-display");
const bookAsks = document.getElementById("book-asks");
const bookBids = document.getElementById("book-bids");
const statBalance = document.getElementById("stat-balance");
const statPosition = document.getElementById("stat-position");
const statAvgPrice = document.getElementById("stat-avg-price");
const statPnl = document.getElementById("stat-pnl");
const terminalOutput = document.getElementById("terminal-output");
const btnClearLogs = document.getElementById("btn-clear-logs");
const activeOrdersTableBody = document.getElementById("active-orders-table-body");
const analysisConnBadge = document.getElementById("analysis-conn-badge");
const anForecast = document.getElementById("an-forecast");
const anCanTrade = document.getElementById("an-can-trade");
const anPEnsemble = document.getElementById("an-p-ensemble");
const anEdge = document.getElementById("an-edge");
const anEv = document.getElementById("an-ev");
const anKelly = document.getElementById("an-kelly");
const anRiskRegime = document.getElementById("an-risk-regime");
const anSecondsLeft = document.getElementById("an-seconds-left");
const anTotalTrades = document.getElementById("an-total-trades");
const anMarketInfo = document.getElementById("an-market-info");

// Initialize application
document.addEventListener("DOMContentLoaded", () => {
    connectWebSocket();
    setupEventListeners();
});

// Setup WebSockets connection
function connectWebSocket() {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const host = window.location.host;
    socket = new WebSocket(`${protocol}//${host}/ws/logs`);

    socket.onopen = () => {
        setIndicatorState(wsStatus, "active-pulse-blue", "WS: Connected");
    };

    socket.onmessage = (event) => {
        const payload = JSON.parse(event.data);
        if (payload.type === "log") {
            appendLog(payload.data);
        } else if (payload.type === "status") {
            updateBotStatus(payload.data);
        }
    };

    socket.onclose = () => {
        setIndicatorState(wsStatus, "warning-pulse", "WS: Disconnected");
        // Try to reconnect in 5 seconds
        setTimeout(connectWebSocket, 5000);
    };

    socket.onerror = (err) => {
        console.error("WebSocket error:", err);
    };
}

// Setup Event Listeners
function setupEventListeners() {
    // Mode toggles
    btnDryRun.addEventListener("click", () => setExecutionMode("dry_run"));
    btnLive.addEventListener("click", () => setExecutionMode("live"));

    // Market target: asset + outcome side (used to auto-roll the 15m window)
    selectAsset.addEventListener("change", () => {
        selectedAsset = selectAsset.value;
    });
    btnOutcomeUp.addEventListener("click", () => setOutcomeSide("Up"));
    btnOutcomeDown.addEventListener("click", () => setOutcomeSide("Down"));

    // Bot engine action button
    btnBotToggle.addEventListener("click", toggleBotEngine);

    // Clear logs button
    btnClearLogs.addEventListener("click", () => {
        terminalOutput.innerHTML = "";
    });
}

// Set UI Indicators
function setIndicatorState(element, pulseClass, labelText) {
    const dot = element.querySelector(".status-dot");
    const label = element.querySelector(".status-label");
    
    // Clear dynamic classes
    dot.className = "status-dot";
    dot.classList.add(pulseClass);
    label.textContent = labelText;
}

// Handle Mode Toggle
function setExecutionMode(mode) {
    executionMode = mode;
    if (mode === "dry_run") {
        btnDryRun.classList.add("active");
        btnLive.classList.remove("active");
        walletAddressDisplay.innerHTML = `<span class="info-label">Simulation Wallet:</span>
                                          <span class="info-value text-glow-blue">Simulated (Demo Mode)</span>`;
        appendSystemLog("Switched to Dry-Run Mode. Real-time data will be used, but trades will be simulated.");
    } else {
        btnDryRun.classList.remove("active");
        btnLive.classList.add("active");
        walletAddressDisplay.innerHTML = `<span class="info-label">Live Mainnet Account:</span>
                                          <span class="info-value text-glow-red">Configured in .env</span>`;
        appendSystemLog("Switched to Live Trading Mode. Actioning requires py-clob-client and private keys in backend `.env`.");
    }
}

// Handle Up/Down outcome toggle in the Market Target card
function setOutcomeSide(side) {
    selectedOutcomeName = side;
    btnOutcomeUp.classList.toggle("active", side === "Up");
    btnOutcomeDown.classList.toggle("active", side === "Down");
}

// Poll order book details
function setupOrderbookPolling() {
    if (orderbookPollInterval) clearInterval(orderbookPollInterval);
    orderbookPollInterval = setInterval(fetchOrderbook, 3000);
}

// Fetch order book details
async function fetchOrderbook() {
    if (!selectedTokenId) return;

    try {
        const response = await fetch(`/api/orderbook?token_id=${selectedTokenId}`);
        if (!response.ok) throw new Error("Order book request failed");
        
        const book = await response.json();
        renderOrderbook(book);
    } catch (err) {
        console.error("Error fetching orderbook:", err);
    }
}

// Clear order book UI
function resetOrderbookLadder() {
    bookAsks.innerHTML = `
        <div class="ladder-row header">
            <span>Ask Price</span>
            <span>Quantity</span>
            <span>Depth</span>
        </div>
        <div class="empty-book-label">Select outcome to view asks</div>
    `;
    bookBids.innerHTML = `
        <div class="ladder-row header">
            <span>Bid Price</span>
            <span>Quantity</span>
            <span>Depth</span>
        </div>
        <div class="empty-book-label">Select outcome to view bids</div>
    `;
}

// Render the ladder
function renderOrderbook(book) {
    const bids = book.bids || [];
    const asks = book.asks || [];
    
    // Calculates mid price
    if (bids.length > 0 && asks.length > 0) {
        // CLOB ordena los dos lados de PEOR a MEJOR (bids ascendente, asks
        // descendente), así que bids[0]/asks[0] daban el peor precio de cada
        // lado y el "spread" mostrado aquí era el ancho completo del libro
        // (p.ej. 98c) en vez del toque real (1c). Mismo fallo que tenía bot.py.
        const bestBid = Math.max(...bids.map((b) => parseFloat(b.price)));
        const bestAsk = Math.min(...asks.map((a) => parseFloat(a.price)));
        const midPrice = (bestBid + bestAsk) / 2.0;
        midPriceDisplay.textContent = `$${midPrice.toFixed(2)}`;
        
        const spread = bestAsk - bestBid;
        spreadValueDisplay.textContent = `$${spread.toFixed(3)} (${((spread/midPrice)*100).toFixed(1)}%)`;
    } else {
        midPriceDisplay.textContent = "--";
        spreadValueDisplay.textContent = "--";
    }

    // Render Asks (Sell Orders - top of ladder, usually sorted low-to-high but we display them high-to-low for vertical orientation)
    bookAsks.innerHTML = `
        <div class="ladder-row header">
            <span>Ask Price</span>
            <span>Quantity</span>
            <span>Depth</span>
        </div>
    `;
    if (asks.length === 0) {
        bookAsks.innerHTML += `<div class="empty-book-label">No active asks</div>`;
    } else {
        // Take top 5 asks and sort high-to-low for rendering descending to mid
        const topAsks = asks.slice(0, 5).reverse();
        let cumulativeDepth = 0;
        const askRows = topAsks.map(ask => {
            const price = parseFloat(ask.price);
            const size = parseFloat(ask.size);
            cumulativeDepth += size;
            return { price, size, cumulativeDepth };
        });
        
        const maxDepth = cumulativeDepth || 1;
        
        askRows.forEach(row => {
            const pct = (row.cumulativeDepth / maxDepth) * 100;
            const rDiv = document.createElement("div");
            rDiv.className = "ladder-row";
            rDiv.innerHTML = `
                <div class="depth-bar" style="width: ${pct}%"></div>
                <span>$${row.price.toFixed(2)}</span>
                <span>${row.size.toLocaleString(undefined, {maximumFractionDigits: 0})}</span>
                <span>${row.cumulativeDepth.toLocaleString(undefined, {maximumFractionDigits: 0})}</span>
            `;
            bookAsks.appendChild(rDiv);
        });
    }

    // Render Bids (Buy Orders - bottom of ladder, sorted high-to-low)
    bookBids.innerHTML = `
        <div class="ladder-row header">
            <span>Bid Price</span>
            <span>Quantity</span>
            <span>Depth</span>
        </div>
    `;
    if (bids.length === 0) {
        bookBids.innerHTML += `<div class="empty-book-label">No active bids</div>`;
    } else {
        const topBids = bids.slice(0, 5);
        let cumulativeDepth = 0;
        const bidRows = topBids.map(bid => {
            const price = parseFloat(bid.price);
            const size = parseFloat(bid.size);
            cumulativeDepth += size;
            return { price, size, cumulativeDepth };
        });
        
        const maxDepth = cumulativeDepth || 1;
        
        bidRows.forEach(row => {
            const pct = (row.cumulativeDepth / maxDepth) * 100;
            const rDiv = document.createElement("div");
            rDiv.className = "ladder-row";
            rDiv.innerHTML = `
                <div class="depth-bar" style="width: ${pct}%"></div>
                <span>$${row.price.toFixed(2)}</span>
                <span>${row.size.toLocaleString(undefined, {maximumFractionDigits: 0})}</span>
                <span>${row.cumulativeDepth.toLocaleString(undefined, {maximumFractionDigits: 0})}</span>
            `;
            bookBids.appendChild(rDiv);
        });
    }
}

// Log actions
function appendLog(log) {
    const div = document.createElement("div");
    div.className = `log-line ${log.level.toLowerCase()}-line`;
    div.innerHTML = `<span class="font-mono text-muted">[${log.timestamp.split(" ")[1]}]</span> [${log.level.toUpperCase()}] ${log.message}`;
    
    terminalOutput.appendChild(div);
    // Auto-scroll
    terminalOutput.scrollTop = terminalOutput.scrollHeight;
}

function appendSystemLog(message) {
    appendLog({
        timestamp: new Date().toISOString().replace('T', ' ').substring(0, 19),
        level: "system",
        message: message
    });
}

// Start / Stop bot engine
async function toggleBotEngine() {
    if (isBotRunning) {
        // Stop engine
        try {
            const res = await fetch("/api/bot/stop", { method: "POST" });
            if (!res.ok) throw new Error("Failed to stop bot");
        } catch (err) {
            console.error(err);
            appendSystemLog("Error stopping bot: " + err.message);
        }
    } else {
        // Start engine
        const orderSize = parseFloat(inputOrderSize.value);
        const spread = parseFloat(inputSpread.value);
        
        if (isNaN(orderSize) || orderSize < 1.0) {
            alert("Order size must be at least 1 USDC");
            return;
        }
        if (isNaN(spread) || spread < 0.1) {
            alert("Spread must be at least 0.1%");
            return;
        }

        // No manual token_id: auto_roll=True lets the backend (market_resolver.py)
        // pick and keep following the live 15m window for the chosen asset/side.
        const payload = {
            auto_roll: true,
            asset: selectedAsset,
            outcome_name: selectedOutcomeName,
            market_title: `${selectedAsset.toUpperCase()} Up/Down (auto-roll)`,
            mode: executionMode,
            strategy: selectStrategy.value,
            order_size_usdc: orderSize,
            spread_pct: spread
        };

        try {
            const res = await fetch("/api/bot/start", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            });
            
            if (!res.ok) {
                const errData = await res.json();
                let errorMsg = "Failed to start bot";
                if (errData && errData.detail) {
                    if (typeof errData.detail === "string") {
                        errorMsg = errData.detail;
                    } else if (Array.isArray(errData.detail)) {
                        errorMsg = errData.detail.map(err => {
                            const field = err.loc ? err.loc.join('.') : 'field';
                            return `${field}: ${err.msg}`;
                        }).join("; ");
                    }
                }
                throw new Error(errorMsg);
            }
        } catch (err) {
            console.error(err);
            appendSystemLog("Error starting bot: " + err.message);
            alert("Error: " + err.message);
        }
    }
}

// Sync Bot Status with UI
function updateBotStatus(data) {
    isBotRunning = data.is_running;

    // Always refresh the analysis bridge + trade/market info, running or not,
    // since these reflect the last known state of active_bot on the backend.
    updateAnalysisBridge(data);

    if (isBotRunning) {
        // Sync the order book ladder + active-token badge to the token the
        // backend is ACTUALLY trading. auto_roll=True means bot.py resolves
        // its own 15m BTC/ETH/... window server-side (via market_resolver.py),
        // so we can't know the real token_id until the backend reports it.
        if (data.token_id && data.token_id !== selectedTokenId) {
            selectedTokenId = data.token_id;
            activeTokenDisplay.textContent = selectedTokenId.substring(0, 12) + "...";
            activeTokenDisplay.title = selectedTokenId;

            if (data.market_title) {
                selectedMarketInfo.classList.remove("hidden");
                bannerQuestion.textContent = data.market_title;
                bannerOutcomeGroup.innerHTML = `
                    <button class="outcome-btn ${data.outcome_name === 'Down' ? 'no-btn' : 'yes-btn'} active" disabled>
                        ${(data.outcome_name || "--").toUpperCase()}${data.auto_roll ? " (auto_roll)" : ""}
                    </button>
                `;
            }

            fetchOrderbook();
            setupOrderbookPolling();
        }

        // Update dashboard indicators
        if (data.mode === "dry_run") {
            setIndicatorState(botStatusIndicator, "active-pulse-blue", "Engine: Simulating");
        } else {
            setIndicatorState(botStatusIndicator, "active-pulse-green", "Engine: LIVE Active");
        }
        
        // Disable strategy adjustments while running
        inputOrderSize.disabled = true;
        inputSpread.disabled = true;
        selectStrategy.disabled = true;
        btnDryRun.disabled = true;
        btnLive.disabled = true;
        selectAsset.disabled = true;
        btnOutcomeUp.disabled = true;
        btnOutcomeDown.disabled = true;
        
        // Update toggle button state
        btnBotToggle.innerHTML = `<i class="fa-solid fa-square-full"></i> Stop Bot Engine`;
        btnBotToggle.className = "action-btn stop-btn";
        btnBotToggle.disabled = false;
        
        // Sync simulator values
        statBalance.textContent = `$${data.usdc_balance.toFixed(2)}`;
        statPosition.textContent = `${data.position.toFixed(2)}`;
        statAvgPrice.textContent = `$${data.avg_buy_price.toFixed(3)}`;
        
        const pnl = data.realized_pnl;
        statPnl.textContent = `${pnl >= 0 ? '+' : ''}$${pnl.toFixed(2)}`;
        statPnl.className = `stat-val font-mono ${pnl >= 0 ? 'text-glow-green' : 'text-glow-red'}`;
        
        // Render Active orders table
        renderActiveOrdersTable(data.open_buy_order, data.open_sell_order);

    } else {
        // Update indicators
        setIndicatorState(botStatusIndicator, "inactive-dot", "Engine: Inactive");

        // Stop polling the (now stale) auto-rolled market's order book. The
        // ladder keeps showing its last snapshot for review, it just won't
        // keep refreshing for a session that no longer exists.
        if (orderbookPollInterval) {
            clearInterval(orderbookPollInterval);
            orderbookPollInterval = null;
        }
        
        // Re-enable settings
        inputOrderSize.disabled = false;
        inputSpread.disabled = false;
        selectStrategy.disabled = false;
        btnDryRun.disabled = false;
        btnLive.disabled = false;
        selectAsset.disabled = false;
        btnOutcomeUp.disabled = false;
        btnOutcomeDown.disabled = false;
        
        // Set toggle button back to start (always available -- asset/side always have a value)
        btnBotToggle.innerHTML = `<i class="fa-solid fa-play"></i> Start Bot Engine`;
        btnBotToggle.className = "action-btn start-btn";
        btnBotToggle.disabled = false;

        // Clear active orders table
        activeOrdersTableBody.innerHTML = `
            <tr>
                <td colspan="4" class="no-orders">No active simulated orders resting on book</td>
            </tr>
        `;
    }
}

// Populate the "Analysis Bridge" card from the Node core signal + bot status.
// data.analysis_signal comes from backend/analysis_client.py (AnalysisSignal),
// bridged from server.js /api/summary (GBM + logistic regression + Kelly).
function updateAnalysisBridge(data) {
    const sig = data.analysis_signal;

    // Total trades + active market info are independent of the signal itself.
    anTotalTrades.textContent = data.total_trades != null ? data.total_trades : "0";
    if (data.market_title) {
        const rollLabel = data.auto_roll ? `auto_roll: ${(data.asset || "").toUpperCase()}` : "manual";
        anMarketInfo.textContent = `${data.market_title} (${data.outcome_name || "--"}, ${rollLabel})`;
    } else {
        anMarketInfo.textContent = "-- (auto_roll: --)";
    }

    if (!sig) {
        analysisConnBadge.textContent = "No Signal";
        analysisConnBadge.className = "analysis-conn-badge";
        anForecast.textContent = "--";
        anCanTrade.textContent = "--";
        anCanTrade.className = "stat-val font-mono";
        anPEnsemble.textContent = "--";
        anEdge.textContent = "--";
        anEv.textContent = "--";
        anKelly.textContent = "--";
        anRiskRegime.textContent = "--";
        anRiskRegime.className = "stat-val font-mono";
        anSecondsLeft.textContent = "--";
        return;
    }

    // Connection badge: sig.ok reflects whether /api/summary was reachable and parseable.
    if (sig.ok) {
        analysisConnBadge.textContent = "Connected";
        analysisConnBadge.className = "analysis-conn-badge conn-ok";
    } else {
        analysisConnBadge.textContent = "Signal Error";
        analysisConnBadge.className = "analysis-conn-badge conn-error";
    }

    anForecast.textContent = sig.forecast || sig.outcome_side || "--";

    const canTrade = sig.can_trade;
    anCanTrade.textContent = canTrade == null ? "--" : (canTrade ? "Yes" : "No");
    anCanTrade.className = `stat-val font-mono ${canTrade == null ? "" : (canTrade ? "trade-yes" : "trade-no")}`;

    anPEnsemble.textContent = sig.p_ensemble != null ? `${(sig.p_ensemble * 100).toFixed(1)}%` : "--";
    anEdge.textContent = sig.edge_pct != null ? `${sig.edge_pct >= 0 ? "+" : ""}${sig.edge_pct.toFixed(2)}%` : "--";
    anEv.textContent = sig.ev != null ? sig.ev.toFixed(4) : "--";
    anKelly.textContent = sig.kelly_fraction != null ? `${(sig.kelly_fraction * 100).toFixed(2)}%` : "--";

    const regime = sig.risk_regime || "--";
    anRiskRegime.textContent = regime;
    const regimeClass = regime === "LOW" ? "regime-low" : regime === "MEDIUM" ? "regime-medium" : regime === "HIGH" ? "regime-high" : "";
    anRiskRegime.className = `stat-val font-mono ${regimeClass}`;

    anSecondsLeft.textContent = sig.seconds_left != null ? `${Math.round(sig.seconds_left)}s` : "--";
}

// Render active orders in the table
function renderActiveOrdersTable(buyOrder, sellOrder) {
    if (!buyOrder && !sellOrder) {
        activeOrdersTableBody.innerHTML = `
            <tr>
                <td colspan="4" class="no-orders">No active simulated orders resting on book</td>
            </tr>
        `;
        return;
    }

    activeOrdersTableBody.innerHTML = "";
    
    if (buyOrder) {
        const row = document.createElement("tr");
        row.innerHTML = `
            <td><span class="order-badge badge-buy">BUY</span></td>
            <td><span class="order-price">$${buyOrder.price.toFixed(2)}</span></td>
            <td><span class="order-qty">${buyOrder.quantity.toFixed(2)}</span></td>
            <td><span class="order-status">Resting</span></td>
        `;
        activeOrdersTableBody.appendChild(row);
    }
    
    if (sellOrder) {
        const row = document.createElement("tr");
        row.innerHTML = `
            <td><span class="order-badge badge-sell">SELL</span></td>
            <td><span class="order-price">$${sellOrder.price.toFixed(2)}</span></td>
            <td><span class="order-qty">${sellOrder.quantity.toFixed(2)}</span></td>
            <td><span class="order-status">Resting</span></td>
        `;
        activeOrdersTableBody.appendChild(row);
    }
}
