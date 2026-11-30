"""Simulación de una estrategia con TP/SL en USD totales de la operación (qty N, sin pyramiding).

Orden por vela i (como Pine con ``process_orders_on_close=true``):

1. Si hay posición abierta de una vela anterior, se revisa la salida con el
   high/low de la vela i. Largo: si ``low <= SL`` sale en ``SL - 1 tick``;
   si no, si ``high >= TP`` sale en ``TP``. Si ambos caen en la vela, gana SL.
   Corto en espejo. Supuesto: sin relleno por gap (se usa el precio del nivel,
   no la apertura de la vela).
2. Señales de la vela i al cierre (ya precalculadas).
3. Entrada si hay flanco (``soloPrimeraVela``) y la cuenta está plana: largo
   en ``close + 1 tick``, corto en ``close - 1 tick``. La salida se revisa
   desde la vela i+1. Tras una salida en la vela j, se puede entrar en j.

Una posición todavía abierta al final de los datos no cuenta como operación.

Bloqueo 16:00-18:40 ET (regla fundamental, igual que la estrategia NT8): no se
mantienen posiciones abiertas ni se abren nuevas en ese horario. Por marca de
CIERRE de la vela (``om + 1``):

* Sin entradas en velas que cierran en [15:59, 18:40): la orden se llenaría con
  la cuenta obligada a quedar plana. Desde la vela que cierra 18:40 se puede entrar.
* Con posición abierta, en la vela que cierra en [15:59, 18:40) se revisa primero
  TP/SL (paso 1) y, si sigue abierta, sale a mercado al cierre con 1 tick de
  slippage (``reason = "CIERRE"``). La vela que cierra 15:59 es la última antes
  de las 16:00, así que la salida se llena antes del bloqueo.
* Si no existe la vela que cierra 15:59 (hueco de datos o cierre anticipado de
  feriado, p. ej. 13:00), sale al cierre de la última vela anterior al bloqueo.
  Tampoco se entra en esa última vela (NT8 ya estaría saliendo por cierre de sesión).

Contratos ``qty``: TP/SL son USD TOTALES de la operación (todos los contratos),
así que la distancia en puntos se divide entre qty: ``points_for`` =
usd / (point_value x qty) (MNQ, SL 600: qty 1 -> 300 puntos, qty 4 -> 75).
Sin redondeo a tick: el PnL bruto en TP es exactamente tp_usd. Slippage = 1 tick
del instrumento por orden (precio de fill). Todo sale del instrumento
(``engine.INSTRUMENTS``): PnL = diferencia de precio x point_value x qty -
comision_rt x qty (MNQ: x 2 y 4 USD por contrato; NQ: x 20 y 4 USD por contrato).

Una posición a la vez: tras cada corrida ``check_no_overlap`` verifica que la
salida de la operación k sea <= la entrada de la k+1 (la vela de salida puede
alojar la siguiente entrada a su cierre) y lanza ``OverlapError`` si no.

Por eficiencia se recorren solo las velas candidatas a entrada (flanco ya
calculado) y, con posición abierta, las velas hasta la salida.
"""

from dataclasses import dataclass

from . import DEFAULT_SIMBOLO, INSTRUMENTS


@dataclass
class Trade:
    entry_index: int
    exit_index: int
    side: int  # 1 largo, -1 corto
    entry: float
    exit: float
    pnl_usd: float
    reason: str  # "TP" | "SL" | "CIERRE"


def entry_candidates(buy, sell, start=0, edge=True):
    """Lista ordenada de (indice, lado) de velas que cumplen la condición de entrada."""
    n = len(buy)
    out = []
    for i in range(max(start, 0), n):
        bi = buy[i]
        si = sell[i]
        if not (bi or si):
            continue
        if bi and (not edge or i == 0 or not buy[i - 1]):
            out.append((i, 1))
        elif si and (not edge or i == 0 or not sell[i - 1]):
            out.append((i, -1))
    return out


BLOQUEO_INI = 16 * 60  # 16:00 ET: sin posiciones desde aqui
BLOQUEO_FIN = 18 * 60 + 40  # 18:40 ET: se puede volver a entrar


def en_bloqueo(om_i):
    """True si la vela (apertura ``om_i``) cierra en [15:59, 18:40) ET."""
    c = (om_i + 1) % 1440
    return BLOQUEO_INI - 1 <= c < BLOQUEO_FIN


def cruza_bloqueo(om_prev, om_j):
    """True si la vela j cierra DESPUÉS del inicio del bloqueo (cierre 15:59) siguiente
    al cierre de la vela anterior sin que exista la vela que cierra 15:59: hueco de datos
    (cierre anticipado de feriado, falta de velas). La posición debió salir antes."""
    tp, tj = om_prev + 1, om_j + 1
    ws = (tp // 1440) * 1440 + BLOQUEO_INI - 1
    if tp >= ws:
        ws += 1440
    return tj > ws


def points_for(usd, instrument, qty=1):
    """Distancia en puntos de un TP/SL en USD TOTALES de la operación con ``qty`` contratos."""
    return usd / (instrument.point_value * qty)


class OverlapError(RuntimeError):
    """Dos operaciones abiertas a la vez."""


def count_overlaps(trades):
    """Pares consecutivos donde la operación k+1 entra antes de que salga la k."""
    return sum(1 for a, b in zip(trades, trades[1:]) if b.entry_index < a.exit_index)


def check_no_overlap(trades):
    n = count_overlaps(trades)
    if n:
        raise OverlapError("%d operaciones solapadas" % n)
    return 0


def simulate(bars, buy, sell, tp_usd, sl_usd, start=0, edge=True,
             candidates=None, qty=1, instrument=None):
    """``instrument``: ``engine.Instrument`` (por defecto el de ``DEFAULT_SIMBOLO``)."""
    ins = instrument if instrument is not None else INSTRUMENTS[DEFAULT_SIMBOLO]
    point_value, tick, commission_rt = ins.point_value, ins.tick, ins.commission_rt
    high, low, close, om = bars.high, bars.low, bars.close, bars.om
    n = len(close)
    tp_pts = points_for(tp_usd, ins, qty)
    sl_pts = points_for(sl_usd, ins, qty)
    if candidates is None:
        candidates = entry_candidates(buy, sell, start, edge)
    trades = []
    free_from = 0  # primera vela en la que se puede entrar (cuenta plana)
    for i, side in candidates:
        if i < free_from or en_bloqueo(om[i]) or (i + 1 < n and cruza_bloqueo(om[i], om[i + 1])):
            continue
        entry = close[i] + side * tick
        sl_px = entry - side * sl_pts
        tp_px = entry + side * tp_pts
        j = i + 1
        while j < n:
            if cruza_bloqueo(om[j - 1], om[j]):
                j -= 1
                ex, reason = close[j] - side * tick, "CIERRE"
                break
            if side == 1:
                if low[j] <= sl_px:
                    ex, reason = sl_px - tick, "SL"
                    break
                if high[j] >= tp_px:
                    ex, reason = tp_px, "TP"
                    break
            else:
                if high[j] >= sl_px:
                    ex, reason = sl_px + tick, "SL"
                    break
                if low[j] <= tp_px:
                    ex, reason = tp_px, "TP"
                    break
            if en_bloqueo(om[j]):
                ex, reason = close[j] - side * tick, "CIERRE"
                break
            j += 1
        else:
            return trades
        pnl = (ex - entry) * side * point_value * qty - commission_rt * qty
        trades.append(Trade(i, j, side, entry, ex, pnl, reason))
        free_from = j  # step 1 deja la cuenta plana antes de step 3 en la vela j
    return trades
