# Historial de posicionamiento BTC en Hyperliquid

Recolector que guarda cada 30 minutos una instantánea de las posiciones BTC de las carteras de Hyperliquid que
observa: **precio de liquidación**, **stops y take profits** abiertos, y su **grupo por tamaño de cuenta y por PnL
histórico**. Sirve para validar más adelante hipótesis como si los clusters de liquidaciones atraen el precio o si la
cohorte perdedora funciona como indicador contrario.

Sólo usa la API **pública** de Hyperliquid (`https://api.hyperliquid.xyz/info` y el canal `trades` del WebSocket).
Sin claves, sin cuentas y sin órdenes.

## Dónde están los datos
- Rama **`data`**: `data/snapshots/AAAA/MM/DD/HHMM.json.gz` (una instantánea por fichero, hora UTC real de captura).
- `state/pool.json`: carteras descubiertas. `state/pnl.json`: PnL histórico leído y cuándo.
- Resumen: `python -m collector.read <carpeta>/data/snapshots`.

## Contenido de cada instantánea
| Campo | Qué es |
|---|---|
| `market` | mark, oráculo, OI (BTC, un lado), funding horario |
| `positions[]` | cartera, lado, tamaño, nocional, entrada, `liq` (liquidationPx del exchange), apalancamiento, valor de cuenta, grupo por tamaño, PnL histórico y grupo por PnL, con `pnl_read_ms` y `read_ms` |
| `orders[]` | SL / TP / LIMIT de las carteras con más nocional: precio, tamaño, `ro` (reduce-only), `role` |
| `derived.move_table` | «si el precio llega aquí» a ±0,5/1/2/3/5/10 %: liquidaciones, stops que cierran, stops de entrada, TP y reparto por grupo |
| `derived.size_groups` / `pnl_groups` | % largo por grupo |
| `coverage` | carteras leídas, errores, duración y `share_of_hl_oi_pct` |

`role` de un stop: reduce-only (o TP/SL de posición completa) → `CIERRA_CORTO` (compra) / `CIERRA_LARGO` (venta);
si no, `ENTRADA_COMPRA` / `ENTRADA_VENTA` (p. ej. stop de compra para entrar en una ruptura).

## Grupos (umbrales fijos)
- Tamaño (valor de cuenta): Titán ≥ 10 M$, Ballena 1–10 M$, Tiburón 250 k–1 M$, Delfín 50–250 k$, Pez 10–50 k$, Gamba.
- PnL histórico (`portfolio` → `allTime`): Élite ≥ 1 M$, Muy rentable 100 k–1 M$, Rentable 10–100 k$, Casi plano ±,
  Perdedor −10 k a −100 k$, Muy perdedor −100 k a −1 M$, Quemado < −1 M$.
  Equivalencias aproximadas con HyperTracker: Muy rentable ≈ Smart Money, Élite ≈ Money Printer, Quemado ≈ Giga-Rekt.

## Limitaciones (leer antes de sacar conclusiones)
- **Cobertura parcial.** Sólo carteras vistas en operaciones BTC ≥ 1 k$ (2,5 min de escucha por pasada) desde que arrancó el recolector. Crece con
  los días. La cobertura del OI va en cada fila: no comparar filas con coberturas muy distintas sin normalizar.
- **Órdenes sólo de las 120 carteras con más nocional.**
- **Etiquetas point-in-time.** El grupo por PnL es el que se conocía en la hora de la fila (se refresca como mucho una
  vez al día). No reetiquetar el pasado con el PnL actual: eso sería sesgo de anticipación.
- **Huecos.** GitHub Actions retrasa o salta a veces las ejecuciones programadas. Un hueco se ve por la ausencia de
  fichero y nunca se rellena.
- Los datos de cada fila se leen a lo largo de unos minutos (`read_ms`), no en un instante exacto.
