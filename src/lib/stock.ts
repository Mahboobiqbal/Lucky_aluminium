export type StockStatus = "out" | "low" | "ok";

export const LOW_STOCK_THRESHOLD = 5;

type StockItem = {
  currentStock?: number | null;
  minStock?: number | null;
  stockQty?: number | null;
};

export function getStockStatus(item: StockItem): StockStatus {
  const currentStock = Number(item.currentStock ?? 0);
  const stockQty = Number(item.stockQty ?? 0);
  if (currentStock <= 0 || stockQty <= 0) return "out";
  const threshold = Math.max(LOW_STOCK_THRESHOLD, Number(item.minStock ?? 0));
  if (currentStock < threshold) return "low";
  return "ok";
}
