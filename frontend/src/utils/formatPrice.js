export function formatPrice(val, minDecimals = 2) {
  const num = Number(val);
  if (!Number.isFinite(num)) return "0.00";
  const abs = Math.abs(num);
  if (abs === 0) return "0.00";
  if (abs >= 100) {
    return num.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  if (abs >= 1) {
    return num.toLocaleString(undefined, { minimumFractionDigits: minDecimals, maximumFractionDigits: 4 });
  }
  if (abs >= 0.001) {
    return num.toLocaleString(undefined, { minimumFractionDigits: 4, maximumFractionDigits: 6 });
  }
  return num.toLocaleString(undefined, { minimumFractionDigits: 6, maximumFractionDigits: 8 });
}

export function getPricePrecision(val) {
  const abs = Math.abs(Number(val) || 0);
  if (abs === 0 || abs >= 1) return { precision: 2, minMove: 0.01 };
  if (abs >= 0.01) return { precision: 4, minMove: 0.0001 };
  if (abs >= 0.0001) return { precision: 6, minMove: 0.000001 };
  return { precision: 8, minMove: 0.00000001 };
}
