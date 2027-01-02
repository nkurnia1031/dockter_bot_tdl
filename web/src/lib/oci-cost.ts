export type OciCostSku = {
  sku_part_number: string;
  sku_name: string;
  total_cost: number;
  total_quantity: number;
  unit?: string;
  latest_date?: string;
};

export type OciCostService = {
  service: string;
  total_cost: number;
  total_quantity: number;
  active_days: number;
  latest_date?: string;
  skus: OciCostSku[];
};

export type OciCostDaily = {
  date: string;
  total_cost: number;
  by_service: Record<string, number>;
};

export type OciCostMonth = {
  month: string;
  days_in_month: number;
  days_reported: number;
  latest_date?: string;
  total_cost: number;
  daily: OciCostDaily[];
  services: OciCostService[];
};

export type OciExchangeRate = {
  from: string;
  to: string;
  rate: number;
  source?: string;
  updated_at?: string;
};

export type OciCostReport = {
  available: boolean;
  currency?: string;
  display_currency?: string;
  exchange_rate?: OciExchangeRate;
  region?: string;
  updated_at?: string;
  latest_usage_date?: string;
  available_months?: string[];
  months?: Record<string, OciCostMonth>;
};

export const SERVICE_COLORS = [
  '#3b82f6',
  '#f59e0b',
  '#10b981',
  '#ec4899',
  '#8b5cf6',
  '#06b6d4',
  '#f97316',
  '#84cc16',
];

export function serviceColorMap(services: OciCostService[]): Record<string, string> {
  const map: Record<string, string> = {};
  services.forEach((item, idx) => {
    map[item.service] = SERVICE_COLORS[idx % SERVICE_COLORS.length];
  });
  return map;
}

export function convertToIdr(amount: number, fxRate?: number): number {
  const value = Number.isFinite(amount) ? amount : 0;
  const rate = fxRate && Number.isFinite(fxRate) && fxRate > 0 ? fxRate : 1;
  return value * rate;
}

export function formatOciIdr(amount: number, fxRate?: number): string {
  const idr = convertToIdr(amount, fxRate);
  if (idr === 0) return 'Rp 0';
  const abs = Math.abs(idr);
  const digits = abs < 1 ? 2 : 0;
  return `Rp ${idr.toLocaleString('id-ID', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

export function formatOciCurrency(amount: number, currency = 'SGD'): string {
  const value = Number.isFinite(amount) ? amount : 0;
  const digits = value > 0 && value < 0.01 ? 6 : value > 0 && value < 1 ? 4 : 2;
  return `${currency} ${value.toLocaleString('id-ID', {
    minimumFractionDigits: Math.min(2, digits),
    maximumFractionDigits: digits,
  })}`;
}

export function formatMonthLabel(monthKey: string): string {
  const match = /^(\d{4})-(\d{2})$/.exec(monthKey);
  if (!match) return monthKey;
  const date = new Date(Date.UTC(Number(match[1]), Number(match[2]) - 1, 1));
  return date.toLocaleDateString('id-ID', { month: 'long', year: 'numeric', timeZone: 'UTC' });
}

export function formatShortDay(dateStr: string): string {
  return dateStr.length >= 10 ? dateStr.slice(8, 10) : dateStr;
}
