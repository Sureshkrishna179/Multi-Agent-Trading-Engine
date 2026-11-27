import React from 'react';
import { Flame, Newspaper, TrendingUp, TrendingDown, Sparkles, RefreshCw, ArrowUpRight, ArrowDownRight } from 'lucide-react';
import { formatPrice } from '../utils/formatPrice';

export default function TopPicksPanel({
  screenResult,
  activeSymbol,
  onSelectAndAnalyze,
  isScanning,
  isScreening,
  market,
  currency = "₹",
}) {
  if (!screenResult && !isScreening) return null;

  const macro = screenResult?.macro_news;
  const picks = screenResult?.top_picks || [];
  const timeframe = screenResult?.timeframe || (market === "indian" ? "1d" : "4h");
  const screenTime = screenResult?.screen_time_seconds;
  const totalUniverse = screenResult?.total_universe || 50;

  const regimeColor = macro?.regime?.includes("BULLISH")
    ? "text-emerald-400 border-emerald-500/40 bg-emerald-950/30"
    : macro?.regime?.includes("BEARISH")
    ? "text-rose-400 border-rose-500/40 bg-rose-950/30"
    : "text-amber-300 border-amber-500/40 bg-amber-950/30";

  return (
    <div className="bg-[#0b0c16] border border-purple-500/30 rounded-xl p-3.5 shadow-2xl space-y-3 animate-fade-up">
      {/* Header Row: Funnel Summary + Macro News Gate */}
      <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-2.5 pb-2.5 border-b border-[#1a1c2e]">
        <div className="flex flex-wrap items-center gap-2 font-mono">
          <div className="flex items-center space-x-1.5 text-purple-300 font-bold text-xs uppercase tracking-wider">
            <Flame className="w-4 h-4 text-amber-400" />
            <span>
              TOP 5 HIGH-POTENTIAL PICKS ({market === "indian" ? "NSE INDIA" : "CRYPTO"})
            </span>
          </div>
          <span className="text-[10px] px-2 py-0.5 rounded bg-[#141628] border border-[#242847] text-cyan-300">
            TF: {timeframe.toUpperCase()} · {totalUniverse} → {picks.length} FUNNEL
            {screenTime ? ` (${screenTime}s)` : ""}
          </span>
          <span className="text-[10px] text-gray-500">
            0 Gemini cost on remaining {Math.max(0, totalUniverse - picks.length)} · Top {picks.length} auto-analyzed
          </span>
        </div>

        {/* Macro News Pulse */}
        {macro && (
          <div className={`flex flex-wrap items-center gap-2 px-2.5 py-1 rounded-lg border font-mono text-[11px] ${regimeColor}`}>
            <Newspaper className="w-3.5 h-3.5 flex-shrink-0" />
            <span className="font-bold">NEWS PULSE: {macro.regime}</span>
            <span className="opacity-80">({macro.score}/100)</span>
            {macro.fear_greed !== null && macro.fear_greed !== undefined && (
              <span className="px-1.5 py-0.2 rounded bg-black/30 text-[10px]">
                F&amp;G: {macro.fear_greed}
              </span>
            )}
          </div>
        )}
      </div>

      {/* Latest Macro Headline Snippet */}
      {macro?.top_headlines?.length > 0 && (
        <div className="text-[11px] font-mono text-gray-400 bg-[#101222] border border-[#1a1d33] rounded-lg px-3 py-1.5 truncate">
          <span className="text-purple-400 font-semibold mr-2">HEADLINE GATE:</span>
          {macro.top_headlines[0]}
        </div>
      )}

      {/* Loading State */}
      {isScreening && (
        <div className="flex items-center justify-center py-6 space-x-2 font-mono text-xs text-purple-300">
          <RefreshCw className="w-4 h-4 animate-spin text-cyan-400" />
          <span>Screening all {totalUniverse} {market === "indian" ? "Indian stocks" : "Crypto pairs"} + Macro News for 1-2 day setups...</span>
        </div>
      )}

      {/* Top 5 Ranked Cards */}
      {!isScreening && picks.length > 0 && (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-2.5">
          {picks.map((pick) => {
            const isActive = pick.symbol === activeSymbol;
            const isLong = pick.setup_bias === "LONG";
            const movePositive = (pick.signed_move_pct ?? 0) >= 0;

            return (
              <button
                key={pick.symbol}
                onClick={() => onSelectAndAnalyze(pick.symbol)}
                disabled={isScanning}
                className={`text-left rounded-xl p-3 border transition-all font-mono relative group ${
                  isActive
                    ? "bg-gradient-to-br from-[#161936] to-[#0f1122] border-cyan-400/70 shadow-[0_0_15px_#22d3ee22]"
                    : "bg-[#101222] border-[#1d2038] hover:border-purple-500/50 hover:bg-[#14172b]"
                }`}
              >
                {/* Top Rank & Direction */}
                <div className="flex items-center justify-between mb-1.5">
                  <span className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                    pick.rank === 1
                      ? "bg-amber-500/20 text-amber-300 border border-amber-500/40"
                      : "bg-[#191d36] text-gray-400"
                  }`}>
                    #{pick.rank}
                  </span>

                  <span className={`flex items-center space-x-0.5 text-[10px] font-bold px-2 py-0.5 rounded border ${
                    isLong
                      ? "bg-emerald-950/70 text-emerald-400 border-emerald-500/40"
                      : "bg-rose-950/70 text-rose-400 border-rose-500/40"
                  }`}>
                    {isLong ? <ArrowUpRight className="w-3 h-3" /> : <ArrowDownRight className="w-3 h-3" />}
                    <span>{pick.setup_bias}</span>
                  </span>
                </div>

                {/* Symbol & Price */}
                <div className="font-bold text-sm text-white truncate">{pick.symbol}</div>
                <div className="flex items-baseline justify-between mt-0.5">
                  <span className="text-xs text-gray-300">
                    {currency}{formatPrice(pick.latest_price || 0)}
                  </span>
                  <span className={`text-xs font-semibold flex items-center ${
                    movePositive ? "text-emerald-400" : "text-rose-400"
                  }`}>
                    {movePositive ? <TrendingUp className="w-3 h-3 mr-0.5" /> : <TrendingDown className="w-3 h-3 mr-0.5" />}
                    {movePositive ? "+" : ""}{pick.signed_move_pct}%
                  </span>
                </div>

                {/* Metrics Strip */}
                <div className="grid grid-cols-3 gap-1 mt-2 pt-2 border-t border-[#1d2038] text-[10px] text-gray-400">
                  <div>
                    <div className="text-[9px] text-gray-500">VOL</div>
                    <div className="text-cyan-300 font-semibold">{pick.volume_ratio}x</div>
                  </div>
                  <div>
                    <div className="text-[9px] text-gray-500">RSI</div>
                    <div className="text-white font-semibold">{pick.rsi_14}</div>
                  </div>
                  <div>
                    <div className="text-[9px] text-gray-500">POTENTIAL</div>
                    <div className="text-purple-300 font-bold">{pick.screen_score}</div>
                  </div>
                </div>

                {/* Action Hint */}
                <div className="mt-2 flex items-center justify-between text-[10px]">
                  <span className={isActive ? "text-cyan-400 font-bold" : "text-purple-400 group-hover:text-purple-300"}>
                    {isActive && isScanning ? (
                      <span className="flex items-center space-x-1">
                        <RefreshCw className="w-3 h-3 animate-spin" />
                        <span>GEMINI DEBATING...</span>
                      </span>
                    ) : isActive ? (
                      <span className="flex items-center space-x-1">
                        <Sparkles className="w-3 h-3" />
                        <span>ACTIVE SETUP</span>
                      </span>
                    ) : (
                      "CLICK TO ANALYZE →"
                    )}
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
