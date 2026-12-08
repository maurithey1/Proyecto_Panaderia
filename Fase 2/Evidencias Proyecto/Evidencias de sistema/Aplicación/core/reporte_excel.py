# ==============================================================================
# Módulo de Generación de Reportes en Microsoft Excel (.xlsx)
# Proyecto Panadería Los Tres SpA
# ==============================================================================
import io
import json
from decimal import Decimal
from django.utils import timezone
from django.utils.dateparse import parse_date
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from .models import Pedido, DetallePedido
from . import kpis as metricas_kpi


# Paleta de colores oficial de Panadería Los Tres SpA para Excel
COLORES = {
    'banner_bg': '7B4B2A',        # Café artesanal profundo
    'banner_sub_bg': 'F5EFE6',    # Crema institucional
    'encabezado_ventas': '107C41',  # Verde esmeralda Excel / ejecutivo
    'encabezado_items': 'B4532A',   # Terracota artesanal
    'encabezado_kpis': '3E2A1D',    # Café oscuro
    'fila_par': 'FAF6F0',         # Crema muy sutil
    'fila_impar': 'FFFFFF',       # Blanco puro
    'totales_bg': 'EBD9C1',       # Trigo suave contable
    'texto_blanco': 'FFFFFF',
    'texto_oscuro': '2A1C12',
    'texto_suave': '6E5848',
    'borde_gris': 'D6C6B2',
    'borde_oscuro': '8D5B4C',
    # Estados de pedidos
    'estado_pagado_bg': 'E8F5E9',
    'estado_pagado_txt': '1E6B37',
    'estado_pendiente_bg': 'FFF8E1',
    'estado_pendiente_txt': '8A5300',
    'estado_cancelado_bg': 'FFEBEE',
    'estado_cancelado_txt': 'B71C1C',
}


def _crear_bordes(estilo_sup='thin', estilo_inf='thin', color='D6C6B2'):
    """Genera una estructura de bordes estándar para celdas."""
    lado_sup = Side(style=estilo_sup, color=color) if estilo_sup else Side(style=None)
    lado_inf = Side(style=estilo_inf, color=color) if estilo_inf else Side(style=None)
    lado_lat = Side(style='thin', color=color)
    return Border(top=lado_sup, bottom=lado_inf, left=lado_lat, right=lado_lat)


def sanear_celda_exportacion(valor):
    """
    Neutraliza cadenas que comienzan con caracteres de fórmula (=, +, -, @, tabulación o retorno)
    anteponiendo un apóstrofo para evitar inyección de fórmulas en Excel y CSV.
    """
    if isinstance(valor, str) and valor:
        if valor[0] in ('=', '+', '-', '@', '\t', '\r'):
            return "'" + valor
    return valor


def _numero_excel(valor):
    """Convierte Decimal/float a int si es exacto o float si tiene decimales, para tipos numéricos nativos."""
    if valor is None:
        return 0
    dec = Decimal(str(valor))
    if dec == dec.to_integral_value():
        return int(dec)
    return float(dec)


def _formato_cantidad(valor):
    """Retorna el formato numérico de Excel adecuado según si la cantidad es entera o fraccionaria (kg)."""
    dec = Decimal(str(valor or 0))
    return '#,##0' if dec == dec.to_integral_value() else '#,##0.###'


def _unidad_corta(producto):
    """Retorna 'kg' para productos por kilogramo y 'un.' para productos por unidad."""
    return 'kg' if getattr(producto, 'unidad_medida', 'unid') == 'kg' else 'un.'


def _cantidad_texto(detalle):
    """Formatea la cantidad con su unidad real (ej: '1,5 kg' o '3 un.')."""
    cant = Decimal(str(detalle.cantidad))
    unidad = _unidad_corta(detalle.producto)
    if unidad == 'kg':
        cant_txt = format(cant.normalize(), 'f').replace('.', ',')
    else:
        cant_txt = str(int(cant)) if cant == cant.to_integral_value() else format(cant.normalize(), 'f').replace('.', ',')
    return f"{cant_txt} {unidad}"


def _fecha_excel(dt):
    """Convierte un datetime aware a naive en zona horaria local de Chile para Excel."""
    if dt is None:
        return None
    return timezone.localtime(dt).replace(tzinfo=None)


def _ajustar_anchos(ws, max_ancho=52, min_ancho=12):
    """Calcula y aplica el ancho óptimo para cada columna según el largo de sus celdas."""
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        max_len = 0
        for cell in col:
            if cell.row in (1, 2, 3):
                continue
            val = cell.value
            if val is None:
                texto = ''
            elif hasattr(val, 'strftime'):
                texto = 'dd/mm/yyyy hh:mm'
            elif isinstance(val, str) and val.startswith('='):
                texto = '$999.999.999'
            else:
                texto = str(val)
            if '\n' in texto:
                texto = max(texto.split('\n'), key=len)
            max_len = max(max_len, len(texto))
        ancho = max(min(max_len + 4, max_ancho), min_ancho)
        ws.column_dimensions[col_letter].width = ancho


def _aplicar_estilo_estado(celda, codigo_estado):
    """Aplica relleno y color tipográfico según el estado del pedido."""
    if codigo_estado in ('PAGADO', 'LISTO', 'ENTREGADO'):
        celda.fill = PatternFill(start_color=COLORES['estado_pagado_bg'], end_color=COLORES['estado_pagado_bg'], fill_type='solid')
        celda.font = Font(name='Segoe UI', size=9.5, bold=True, color=COLORES['estado_pagado_txt'])
    elif codigo_estado == 'CANCELADO':
        celda.fill = PatternFill(start_color=COLORES['estado_cancelado_bg'], end_color=COLORES['estado_cancelado_bg'], fill_type='solid')
        celda.font = Font(name='Segoe UI', size=9.5, bold=True, color=COLORES['estado_cancelado_txt'])
    else:
        celda.fill = PatternFill(start_color=COLORES['estado_pendiente_bg'], end_color=COLORES['estado_pendiente_bg'], fill_type='solid')
        celda.font = Font(name='Segoe UI', size=9.5, bold=True, color=COLORES['estado_pendiente_txt'])


class SinDatosExportacion(Exception):
    """Se lanza cuando no existen ventas o transacciones válidas en el período consultado."""


class RangoFechasInvalido(ValueError):
    """Se lanza cuando la fecha de inicio ('desde') es posterior a la fecha de término ('hasta')."""


def generar_libro_excel_kpis(periodo='todo', desde=None, hasta=None):
    """
    Genera un archivo Excel (.xlsx) estructurado, con diseño profesional,
    múltiples hojas de trabajo, autofiltros, tipos de datos nativos y formato CLP.
    Lanza RangoFechasInvalido si 'desde' > 'hasta' y SinDatosExportacion si no hay ventas.
    """
    rango = metricas_kpi._obtener_rango_fechas(periodo, desde, hasta)
    inicio = rango.get('inicio_actual')
    fin = rango.get('fin_actual')

    fecha_desde = parse_date(str(desde)) if desde else None
    fecha_hasta = parse_date(str(hasta)) if hasta else None

    if (fecha_desde and fecha_hasta and fecha_desde > fecha_hasta) or (inicio and fin and inicio > fin):
        raise RangoFechasInvalido(
            'Rango de fechas inválido: la fecha "Desde" no puede ser posterior a la fecha "Hasta". '
            'No se descargó ningún archivo.'
        )

    estados_validos = ['PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO']
    pedidos_qs = Pedido.objects.filter(estado__in=estados_validos)
    if inicio and fin:
        pedidos_qs = pedidos_qs.filter(fecha__gte=inicio, fecha__lte=fin)
    pedidos_qs = pedidos_qs.order_by('id')

    if not pedidos_qs.exists():
        nombre_periodo = rango.get('nombre_periodo', 'el período seleccionado')
        raise SinDatosExportacion(
            f'No hay datos de ventas ni transacciones registradas para el período "{nombre_periodo}". '
            'No se descargó ningún archivo.'
        )

    wb = openpyxl.Workbook()

    pedidos_lista = list(
        pedidos_qs
        .select_related('cliente', 'cliente__user', 'cajero', 'cajero__user', 'pago')
        .prefetch_related('detalles', 'detalles__producto', 'detalles__producto__categoria')
    )

    fecha_emision = timezone.localtime().strftime('%d/%m/%Y %H:%M')
    borde_datos = _crear_bordes(estilo_sup='thin', estilo_inf='thin', color=COLORES['borde_gris'])
    borde_totales = Border(
        top=Side(style='thin', color='7B4B2A'),
        bottom=Side(style='double', color='7B4B2A'),
        left=Side(style='thin', color=COLORES['borde_gris']),
        right=Side(style='thin', color=COLORES['borde_gris']),
    )
    fill_totales = PatternFill(start_color=COLORES['totales_bg'], end_color=COLORES['totales_bg'], fill_type='solid')

    # ==========================================================================
    # HOJA 1: VENTAS Y PEDIDOS (21 COLUMNAS: A -> U)
    # ==========================================================================
    ws1 = wb.active
    ws1.title = "Ventas y Pedidos"
    ws1.views.sheetView[0].showGridLines = True

    ws1.merge_cells('A1:U1')
    celda_titulo = ws1['A1']
    celda_titulo.value = "PANADERÍA LOS TRES SPA — REPORTE DE VENTAS Y TRANSACCIONES"
    celda_titulo.font = Font(name='Segoe UI', size=13, bold=True, color=COLORES['texto_blanco'])
    celda_titulo.fill = PatternFill(start_color=COLORES['banner_bg'], end_color=COLORES['banner_bg'], fill_type='solid')
    celda_titulo.alignment = Alignment(horizontal='center', vertical='center')
    ws1.row_dimensions[1].height = 34

    ws1.merge_cells('A2:U2')
    celda_sub = ws1['A2']
    celda_sub.value = (
        f"Período evaluado: {rango.get('nombre_periodo', 'Histórico completo')} | "
        f"Fecha de emisión: {fecha_emision} | Sistema de Control Gerencial"
    )
    celda_sub.font = Font(name='Segoe UI', size=9.5, italic=True, color=COLORES['texto_suave'])
    celda_sub.fill = PatternFill(start_color=COLORES['banner_sub_bg'], end_color=COLORES['banner_sub_bg'], fill_type='solid')
    celda_sub.alignment = Alignment(horizontal='center', vertical='center')
    ws1.row_dimensions[2].height = 22
    ws1.row_dimensions[3].height = 8

    encabezados_ws1 = [
        ('N° Pedido', 'center'),
        ('Fecha y Hora', 'center'),
        ('Canal de Venta', 'center'),
        ('Estado Pedido', 'center'),
        ('Modalidad Entrega', 'center'),
        ('Dirección / Franja', 'left'),
        ('Tipo de Cliente', 'center'),
        ('Cliente', 'left'),
        ('Correo Electrónico', 'left'),
        ('Teléfono', 'center'),
        ('Cajero Responsable', 'left'),
        ('Medio de Pago', 'center'),
        ('Estado Pago', 'center'),
        ('Código Comprobante', 'center'),
        ('Cantidad Ítems', 'center'),
        ('Productos Comprados', 'left'),
        ('Subtotal Bruto ($ CLP)', 'right'),
        ('Desc. Puntos ($ CLP)', 'right'),
        ('Pts. Canjeados', 'center'),
        ('Pts. Ganados', 'center'),
        ('Total Venta ($ CLP)', 'right'),
    ]

    fila_encabezado = 4
    ws1.row_dimensions[fila_encabezado].height = 26

    for col_idx, (titulo, alig) in enumerate(encabezados_ws1, start=1):
        c = ws1.cell(row=fila_encabezado, column=col_idx, value=titulo)
        c.font = Font(name='Segoe UI', size=10, bold=True, color=COLORES['texto_blanco'])
        c.fill = PatternFill(start_color=COLORES['encabezado_ventas'], end_color=COLORES['encabezado_ventas'], fill_type='solid')
        c.alignment = Alignment(horizontal=alig, vertical='center', wrap_text=False)
        c.border = _crear_bordes(estilo_sup='medium', estilo_inf='medium', color='0B4F28')

    fila_actual = 5
    suma_cantidades_ws1 = Decimal('0')

    for p in pedidos_lista:
        pago = getattr(p, 'pago', None)

        cliente_email = 'N/A'
        cliente_telefono = 'N/A'
        if p.cliente and p.cliente.user:
            cliente_nombre = p.cliente.user.get_full_name().strip() or p.cliente.user.username
            cliente_email = p.cliente.user.email or 'N/A'
            cliente_telefono = (p.cliente.telefono or '').strip() or 'N/A'
        elif p.cliente_nombre_respaldo:
            cliente_nombre = p.cliente_nombre_respaldo
        else:
            cliente_nombre = p.nombre_cliente_display

        metodo_pago = pago.metodo if pago else 'Sin registro'
        estado_pago = pago.get_estado_display() if (pago and hasattr(pago, 'get_estado_display')) else (pago.estado if pago else 'N/A')
        codigo_auth = (pago.codigo_autorizacion if pago and pago.codigo_autorizacion else 'N/A')

        detalles_list = list(p.detalles.all())
        unidades_pedido = sum((Decimal(str(d.cantidad)) for d in detalles_list), Decimal('0'))
        suma_cantidades_ws1 += unidades_pedido

        desglose_items = ' | '.join(
            [
                f"{d.producto.nombre} ({_cantidad_texto(d)} - ${int(round(d.subtotal)):,} CLP)".replace(',', '.')
                for d in detalles_list
            ]
        ) if detalles_list else 'Sin ítems'

        subtotal_bruto_val = int(round(p.subtotal_bruto)) if p.subtotal_bruto else int(round(p.total + (p.descuento_puntos or 0)))
        descuento_pts_val = int(round(p.descuento_puntos or 0))
        pts_canjeados_val = int(p.puntos_canjeados or 0)
        pts_ganados_val = int(p.puntos_ganados or 0)
        total_val = int(round(p.total))

        color_fila = COLORES['fila_par'] if fila_actual % 2 == 0 else COLORES['fila_impar']
        fill_fila = PatternFill(start_color=color_fila, end_color=color_fila, fill_type='solid')

        valores_fila = [
            (p.id, 'center', '0'),
            (_fecha_excel(p.fecha), 'center', 'dd/mm/yyyy hh:mm'),
            (p.nombre_canal_display, 'center', None),
            (p.get_estado_display(), 'center', None),
            (p.get_tipo_entrega_display(), 'center', None),
            (p.direccion_entrega_display, 'left', None),
            (p.tipo_cliente_display, 'center', None),
            (cliente_nombre, 'left', None),
            (cliente_email, 'left', None),
            (cliente_telefono, 'center', None),
            (p.nombre_cajero_display, 'left', None),
            (metodo_pago, 'center', None),
            (estado_pago, 'center', None),
            (codigo_auth, 'center', None),
            (_numero_excel(unidades_pedido), 'center', _formato_cantidad(unidades_pedido)),
            (desglose_items, 'left', None),
            (subtotal_bruto_val, 'right', '"$"#,##0'),
            (descuento_pts_val, 'right', '"$"#,##0'),
            (pts_canjeados_val, 'center', '#,##0'),
            (pts_ganados_val, 'center', '#,##0'),
            (total_val, 'right', '"$"#,##0'),
        ]

        ws1.row_dimensions[fila_actual].height = 20

        for col_idx, (val, alig, fmt) in enumerate(valores_fila, start=1):
            celda = ws1.cell(row=fila_actual, column=col_idx, value=sanear_celda_exportacion(val))
            celda.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            celda.fill = fill_fila
            celda.alignment = Alignment(horizontal=alig, vertical='center')
            celda.border = borde_datos
            if fmt:
                celda.number_format = fmt

        _aplicar_estilo_estado(ws1.cell(row=fila_actual, column=4), p.estado)
        fila_actual += 1

    # Fila Final de Totales Contables (Hoja 1)
    fila_totales = fila_actual
    ws1.row_dimensions[fila_totales].height = 24

    for c_idx in range(1, 22):
        cel = ws1.cell(row=fila_totales, column=c_idx)
        cel.fill = fill_totales
        cel.border = borde_totales
        cel.font = Font(name='Segoe UI', size=10, bold=True, color=COLORES['texto_oscuro'])

    ws1.cell(row=fila_totales, column=1, value="TOTALES").alignment = Alignment(horizontal='center', vertical='center')
    ws1.cell(row=fila_totales, column=2, value=f"{len(pedidos_lista)} pedidos").alignment = Alignment(horizontal='center', vertical='center')

    if pedidos_lista:
        fin_datos_1 = fila_totales - 1
        sumas_ws1 = [
            (15, f"=SUM(O5:O{fin_datos_1})", 'center', _formato_cantidad(suma_cantidades_ws1)),
            (17, f"=SUM(Q5:Q{fin_datos_1})", 'right', '"$"#,##0'),
            (18, f"=SUM(R5:R{fin_datos_1})", 'right', '"$"#,##0'),
            (19, f"=SUM(S5:S{fin_datos_1})", 'center', '#,##0'),
            (20, f"=SUM(T5:T{fin_datos_1})", 'center', '#,##0'),
            (21, f"=SUM(U5:U{fin_datos_1})", 'right', '"$"#,##0'),
        ]
        for col_s, formula_s, alig_s, fmt_s in sumas_ws1:
            c_sum = ws1.cell(row=fila_totales, column=col_s, value=formula_s)
            c_sum.alignment = Alignment(horizontal=alig_s, vertical='center')
            c_sum.number_format = fmt_s

    ws1.auto_filter.ref = f"A4:U{fila_totales - 1}"
    ws1.freeze_panes = "A5"
    _ajustar_anchos(ws1)

    # ==========================================================================
    # HOJA 2: DETALLE POR ÍTEM (16 COLUMNAS: A -> P)
    # ==========================================================================
    ws2 = wb.create_sheet(title="Detalle por Ítem")
    ws2.views.sheetView[0].showGridLines = True

    ws2.merge_cells('A1:P1')
    celda_tit2 = ws2['A1']
    celda_tit2.value = "PANADERÍA LOS TRES SPA — DETALLE NORMALIZADO POR PRODUCTO"
    celda_tit2.font = Font(name='Segoe UI', size=13, bold=True, color=COLORES['texto_blanco'])
    celda_tit2.fill = PatternFill(start_color=COLORES['encabezado_items'], end_color=COLORES['encabezado_items'], fill_type='solid')
    celda_tit2.alignment = Alignment(horizontal='center', vertical='center')
    ws2.row_dimensions[1].height = 34

    ws2.merge_cells('A2:P2')
    celda_sub2 = ws2['A2']
    celda_sub2.value = f"Desglose ítem por ítem | Período: {rango.get('nombre_periodo', 'Histórico completo')} | Emisión: {fecha_emision}"
    celda_sub2.font = Font(name='Segoe UI', size=9.5, italic=True, color=COLORES['texto_suave'])
    celda_sub2.fill = PatternFill(start_color=COLORES['banner_sub_bg'], end_color=COLORES['banner_sub_bg'], fill_type='solid')
    celda_sub2.alignment = Alignment(horizontal='center', vertical='center')
    ws2.row_dimensions[2].height = 22
    ws2.row_dimensions[3].height = 8

    encabezados_ws2 = [
        ('N° Detalle', 'center'),
        ('N° Pedido', 'center'),
        ('Fecha y Hora', 'center'),
        ('Canal de Venta', 'center'),
        ('Estado Pedido', 'center'),
        ('ID Producto', 'center'),
        ('Nombre del Producto', 'left'),
        ('Categoría', 'center'),
        ('Cantidad', 'center'),
        ('Unidad', 'center'),
        ('Precio Unitario ($ CLP)', 'right'),
        ('Subtotal Ítem ($ CLP)', 'right'),
        ('Total Pedido ($ CLP)', 'right'),
        ('Modalidad Entrega', 'center'),
        ('Tipo de Cliente', 'center'),
        ('Cliente', 'left'),
    ]

    ws2.row_dimensions[4].height = 26
    for c_idx, (tit, alig) in enumerate(encabezados_ws2, start=1):
        cel = ws2.cell(row=4, column=c_idx, value=tit)
        cel.font = Font(name='Segoe UI', size=10, bold=True, color=COLORES['texto_blanco'])
        cel.fill = PatternFill(start_color=COLORES['encabezado_items'], end_color=COLORES['encabezado_items'], fill_type='solid')
        cel.alignment = Alignment(horizontal=alig, vertical='center')
        cel.border = _crear_bordes(estilo_sup='medium', estilo_inf='medium', color='8D3613')

    detalles_qs = (
        DetallePedido.objects.filter(pedido__in=pedidos_qs)
        .select_related(
            'pedido', 'pedido__cliente', 'pedido__cliente__user',
            'producto', 'producto__categoria'
        )
        .order_by('pedido__id', 'id')
    )

    fila_d = 5
    suma_cantidades_ws2 = Decimal('0')

    for det in detalles_qs:
        ped = det.pedido
        if ped.cliente and ped.cliente.user:
            cliente_nom = ped.cliente.user.get_full_name().strip() or ped.cliente.user.username
        elif ped.cliente_nombre_respaldo:
            cliente_nom = ped.cliente_nombre_respaldo
        else:
            cliente_nom = ped.nombre_cliente_display

        cat_nom = det.producto.categoria.nombre if det.producto.categoria else 'Sin Categoría'
        unidad_prod = 'kg' if det.producto.unidad_medida == 'kg' else 'unid'
        suma_cantidades_ws2 += Decimal(str(det.cantidad))

        c_fondo = COLORES['fila_par'] if fila_d % 2 == 0 else COLORES['fila_impar']
        p_fill = PatternFill(start_color=c_fondo, end_color=c_fondo, fill_type='solid')

        ws2.row_dimensions[fila_d].height = 20

        valores_d = [
            (det.id, 'center', '0'),
            (ped.id, 'center', '0'),
            (_fecha_excel(ped.fecha), 'center', 'dd/mm/yyyy hh:mm'),
            (ped.nombre_canal_display, 'center', None),
            (ped.get_estado_display(), 'center', None),
            (det.producto.id, 'center', '0'),
            (det.producto.nombre, 'left', None),
            (cat_nom, 'center', None),
            (_numero_excel(det.cantidad), 'center', _formato_cantidad(det.cantidad)),
            (unidad_prod, 'center', None),
            (int(round(det.precio_unitario)), 'right', '"$"#,##0'),
            (int(round(det.subtotal)), 'right', '"$"#,##0'),
            (int(round(ped.total)), 'right', '"$"#,##0'),
            (ped.get_tipo_entrega_display(), 'center', None),
            (ped.tipo_cliente_display, 'center', None),
            (cliente_nom, 'left', None),
        ]

        for col_idx, (v, al, f_num) in enumerate(valores_d, start=1):
            c_d = ws2.cell(row=fila_d, column=col_idx, value=sanear_celda_exportacion(v))
            c_d.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            c_d.fill = p_fill
            c_d.alignment = Alignment(horizontal=al, vertical='center')
            c_d.border = borde_datos
            if f_num:
                c_d.number_format = f_num

        _aplicar_estilo_estado(ws2.cell(row=fila_d, column=5), ped.estado)
        fila_d += 1

    # Totales Hoja 2
    ws2.row_dimensions[fila_d].height = 24
    for c_idx in range(1, 17):
        c_tot2 = ws2.cell(row=fila_d, column=c_idx)
        c_tot2.fill = fill_totales
        c_tot2.border = borde_totales
        c_tot2.font = Font(name='Segoe UI', size=10, bold=True, color=COLORES['texto_oscuro'])

    ws2.cell(row=fila_d, column=1, value="TOTALES").alignment = Alignment(horizontal='center', vertical='center')
    ws2.cell(row=fila_d, column=2, value=f"{fila_d - 5} ítems").alignment = Alignment(horizontal='center', vertical='center')

    if fila_d > 5:
        fin_datos_2 = fila_d - 1
        c_uds2 = ws2.cell(row=fila_d, column=9, value=f"=SUM(I5:I{fin_datos_2})")
        c_uds2.alignment = Alignment(horizontal='center', vertical='center')
        c_uds2.number_format = _formato_cantidad(suma_cantidades_ws2)

        c_sub2 = ws2.cell(row=fila_d, column=12, value=f"=SUM(L5:L{fin_datos_2})")
        c_sub2.alignment = Alignment(horizontal='right', vertical='center')
        c_sub2.number_format = '"$"#,##0'

    ws2.auto_filter.ref = f"A4:P{fila_d - 1}"
    ws2.freeze_panes = "A5"
    _ajustar_anchos(ws2)

    # ==========================================================================
    # HOJA 3: MÉTRICAS Y KPIS (SINCRONIZADA CON core/kpis.py)
    # ==========================================================================
    ws3 = wb.create_sheet(title="Métricas y KPIs")
    ws3.views.sheetView[0].showGridLines = True

    ws3.merge_cells('A1:I1')
    c_kpi_tit = ws3['A1']
    c_kpi_tit.value = "PANADERÍA LOS TRES SPA — RESUMEN EJECUTIVO DE KPIS"
    c_kpi_tit.font = Font(name='Segoe UI', size=13, bold=True, color=COLORES['texto_blanco'])
    c_kpi_tit.fill = PatternFill(start_color=COLORES['encabezado_kpis'], end_color=COLORES['encabezado_kpis'], fill_type='solid')
    c_kpi_tit.alignment = Alignment(horizontal='center', vertical='center')
    ws3.row_dimensions[1].height = 34

    ws3.merge_cells('A2:I2')
    c_kpi_sub = ws3['A2']
    c_kpi_sub.value = (
        f"Indicadores Clave de Rendimiento | Período: {rango.get('nombre_periodo', 'Histórico completo')} | "
        f"Emisión: {fecha_emision}"
    )
    c_kpi_sub.font = Font(name='Segoe UI', size=9.5, italic=True, color=COLORES['texto_suave'])
    c_kpi_sub.fill = PatternFill(start_color=COLORES['banner_sub_bg'], end_color=COLORES['banner_sub_bg'], fill_type='solid')
    c_kpi_sub.alignment = Alignment(horizontal='center', vertical='center')
    ws3.row_dimensions[2].height = 22
    ws3.row_dimensions[3].height = 8

    datos_kpi = metricas_kpi.calcular_metricas_kpi(periodo, desde, hasta)
    graficos_kpi = json.loads(datos_kpi.get('datos_graficos_json') or '{}')

    def _estilizar_cabecera_tabla(ws, fila, col_inicio, columnas, color_hex):
        ws.row_dimensions[fila].height = 24
        for offset, (texto, alig) in enumerate(columnas):
            cel = ws.cell(row=fila, column=col_inicio + offset, value=texto)
            cel.font = Font(name='Segoe UI', size=9.5, bold=True, color=COLORES['texto_blanco'])
            cel.fill = PatternFill(start_color=color_hex, end_color=color_hex, fill_type='solid')
            cel.alignment = Alignment(horizontal=alig, vertical='center')
            cel.border = _crear_bordes(estilo_sup='medium', estilo_inf='medium', color=color_hex)

    # --------------------------------------------------------------------------
    # BLOQUE IZQUIERDO (A:C): 1. INDICADORES GLOBALES DE VENTAS, CAJA Y OPERACIÓN
    # --------------------------------------------------------------------------
    ws3.cell(row=4, column=1, value="1. Indicadores Globales de Ventas, Caja y Operación").font = Font(
        name='Segoe UI', size=11, bold=True, color='7B4B2A'
    )
    _estilizar_cabecera_tabla(
        ws3, 5, 1,
        [('Indicador / Métrica', 'left'), ('Valor', 'right'), ('Detalle / Variación', 'center')],
        '7B4B2A',
    )

    var_ing = datos_kpi.get('variacion_ingresos_pct', 0)
    var_vol = datos_kpi.get('variacion_volumen_pct', 0)
    signo_ing = '+' if var_ing > 0 else ''
    signo_vol = '+' if var_vol > 0 else ''

    metricas_globales = [
        ("Ingresos Totales por Ventas", int(round(datos_kpi.get('total_ingresos', 0))), '"$"#,##0', f"{signo_ing}{var_ing}% vs período previo"),
        ("Volumen de Transacciones", int(datos_kpi.get('volumen_transacciones', 0)), '#,##0', f"{signo_vol}{var_vol}% vs período previo"),
        ("Ticket Promedio General", int(round(datos_kpi.get('ticket_promedio', 0))), '"$"#,##0', "Promedio por pedido válido"),
        ("Ventas Canal POS (Presencial)", int(round(datos_kpi.get('monto_pos', 0))), '"$"#,##0', f"{datos_kpi.get('cant_pos', 0)} ventas ({datos_kpi.get('pct_pos', 0)}%)"),
        ("Ticket Promedio POS", int(round(datos_kpi.get('ticket_promedio_pos', 0))), '"$"#,##0', "Promedio venta en caja"),
        ("Ventas Canal Web (E-commerce)", int(round(datos_kpi.get('monto_web', 0))), '"$"#,##0', f"{datos_kpi.get('cant_web', 0)} pedidos ({datos_kpi.get('pct_web', 0)}%)"),
        ("Ticket Promedio Web", int(round(datos_kpi.get('ticket_promedio_web', 0))), '"$"#,##0', "Promedio pedido online"),
        ("Pedidos Web — Retiro en Tienda", int(datos_kpi.get('cant_retiro', 0)), '#,##0', f"{datos_kpi.get('pct_retiro', 0)}% del canal Web"),
        ("Pedidos Web — Despacho a Domicilio", int(datos_kpi.get('cant_despacho', 0)), '#,##0', f"{datos_kpi.get('pct_despacho', 0)}% del canal Web"),
        ("Exactitud Cuadratura de Caja", round(float(datos_kpi.get('porcentaje_cuadratura', 0)) / 100, 4), '0.0%', f"{datos_kpi.get('cierres_cuadrados', 0)} de {datos_kpi.get('total_cierres', 0)} cierres"),
        ("Diferencia Neta en Caja", int(round(datos_kpi.get('diferencia_neta_acumulada', 0))), '"$"#,##0;-"$"#,##0;"$"0', f"Sobrantes: {datos_kpi.get('cierres_con_sobrante', 0)} | Faltantes: {datos_kpi.get('cierres_con_faltante', 0)}"),
        ("Puntos de Fidelización Vigentes", int(datos_kpi.get('total_puntos_vigentes', 0)), '#,##0', f"{datos_kpi.get('clientes_con_puntos', 0)} cuentas (Prom: {datos_kpi.get('promedio_puntos_cliente', 0)} pts)"),
        ("Producción Diaria Horneada", int(datos_kpi.get('total_unidades_horneadas', 0)), '#,##0', "Unidades producidas en período"),
        ("Alertas Activas de Stock Crítico", int(datos_kpi.get('total_alertas_stock', 0)), '#,##0', "Productos e insumos bajo mínimo"),
    ]

    r_izq = 6
    for nom_m, val_m, fmt_m, det_m in metricas_globales:
        ws3.row_dimensions[r_izq].height = 20
        bg_m = COLORES['fila_par'] if r_izq % 2 == 0 else COLORES['fila_impar']
        fill_m = PatternFill(start_color=bg_m, end_color=bg_m, fill_type='solid')

        c1 = ws3.cell(row=r_izq, column=1, value=nom_m)
        c2 = ws3.cell(row=r_izq, column=2, value=val_m)
        c3 = ws3.cell(row=r_izq, column=3, value=det_m)

        c1.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
        c2.font = Font(name='Segoe UI', size=9.5, bold=True, color=COLORES['texto_oscuro'])
        c3.font = Font(name='Segoe UI', size=9, italic=True, color=COLORES['texto_suave'])

        c1.alignment = Alignment(horizontal='left', vertical='center')
        c2.alignment = Alignment(horizontal='right', vertical='center')
        c3.alignment = Alignment(horizontal='center', vertical='center')

        if fmt_m:
            c2.number_format = fmt_m

        for cel_m in (c1, c2, c3):
            cel_m.fill = fill_m
            cel_m.border = borde_datos
        r_izq += 1

    # --------------------------------------------------------------------------
    # BLOQUE DERECHO (E:I): TABLAS ANALÍTICAS DE PRODUCTOS, CLIENTES Y COSTOS
    # --------------------------------------------------------------------------
    # Tabla 2: Ranking Top 5 Productos Más Vendidos
    ws3.cell(row=4, column=5, value="2. Ranking Top 5 Productos Más Vendidos").font = Font(
        name='Segoe UI', size=11, bold=True, color='B4532A'
    )
    _estilizar_cabecera_tabla(
        ws3, 5, 5,
        [
            ('Ranking', 'center'),
            ('Producto', 'left'),
            ('Categoría', 'center'),
            ('Unidades', 'center'),
            ('Recaudación ($)', 'right'),
        ],
        'B4532A',
    )

    top_lista = datos_kpi.get('top_5_lista', [])
    r_der = 6
    if top_lista:
        for idx_p, prod in enumerate(top_lista, start=1):
            ws3.row_dimensions[r_der].height = 20
            bg_t = COLORES['fila_par'] if r_der % 2 == 0 else COLORES['fila_impar']
            fill_t = PatternFill(start_color=bg_t, end_color=bg_t, fill_type='solid')

            c_rk = ws3.cell(row=r_der, column=5, value=f"#{idx_p}")
            c_rk.alignment = Alignment(horizontal='center', vertical='center')

            c_pr = ws3.cell(row=r_der, column=6, value=sanear_celda_exportacion(prod.get('nombre', '')))
            c_pr.alignment = Alignment(horizontal='left', vertical='center')

            c_ca = ws3.cell(row=r_der, column=7, value=sanear_celda_exportacion(prod.get('categoria', '')))
            c_ca.alignment = Alignment(horizontal='center', vertical='center')

            c_un = ws3.cell(row=r_der, column=8, value=_numero_excel(prod.get('unidades', 0)))
            c_un.alignment = Alignment(horizontal='center', vertical='center')
            c_un.number_format = _formato_cantidad(prod.get('unidades', 0))

            c_din = ws3.cell(row=r_der, column=9, value=int(round(prod.get('recaudacion', 0))))
            c_din.number_format = '"$"#,##0'
            c_din.alignment = Alignment(horizontal='right', vertical='center')

            for c_t in range(5, 10):
                cel_t = ws3.cell(row=r_der, column=c_t)
                cel_t.fill = fill_t
                cel_t.border = borde_datos
                cel_t.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            r_der += 1
    else:
        ws3.cell(row=r_der, column=5, value="Sin ventas de productos en el período").font = Font(name='Segoe UI', size=9.5, italic=True)
        r_der += 1

    # Tabla 3: Segmentación de Compradores
    r_der += 1
    ws3.cell(row=r_der, column=5, value="3. Segmentación de Compradores").font = Font(
        name='Segoe UI', size=11, bold=True, color='107C41'
    )
    r_der += 1
    _estilizar_cabecera_tabla(
        ws3, r_der, 5,
        [
            ('Perfil de Comprador', 'left'),
            ('Pedidos', 'center'),
            ('Participación', 'center'),
            ('Monto ($ CLP)', 'right'),
        ],
        '107C41',
    )
    r_der += 1

    segmentos = [
        (
            "Clientes Registrados (con cuenta)",
            int(datos_kpi.get('cant_registrados', 0)),
            round(float(datos_kpi.get('pct_registrados', 0)) / 100, 4),
            int(round(datos_kpi.get('monto_registrados', 0))),
        ),
        (
            "Invitados Web (sin cuenta)",
            int(datos_kpi.get('cant_invitados_web', 0)),
            round(float(datos_kpi.get('pct_invitados_web', 0)) / 100, 4),
            int(round(datos_kpi.get('monto_invitados_web', 0))),
        ),
        (
            "Mostrador POS (presencial)",
            int(datos_kpi.get('cant_mostrador_pos', 0)),
            round(float(datos_kpi.get('pct_mostrador_pos', 0)) / 100, 4),
            int(round(datos_kpi.get('monto_mostrador_pos', 0))),
        ),
    ]

    for perfil_nom, cant_ped, pct_seg, monto_seg in segmentos:
        ws3.row_dimensions[r_der].height = 20
        bg_s = COLORES['fila_par'] if r_der % 2 == 0 else COLORES['fila_impar']
        fill_s = PatternFill(start_color=bg_s, end_color=bg_s, fill_type='solid')

        ws3.cell(row=r_der, column=5, value=perfil_nom).alignment = Alignment(horizontal='left', vertical='center')

        c_cant = ws3.cell(row=r_der, column=6, value=cant_ped)
        c_cant.number_format = '#,##0'
        c_cant.alignment = Alignment(horizontal='center', vertical='center')

        c_pct = ws3.cell(row=r_der, column=7, value=pct_seg)
        c_pct.number_format = '0.0%'
        c_pct.alignment = Alignment(horizontal='center', vertical='center')

        c_mto = ws3.cell(row=r_der, column=8, value=monto_seg)
        c_mto.number_format = '"$"#,##0'
        c_mto.alignment = Alignment(horizontal='right', vertical='center')

        for c_s in range(5, 9):
            cel_s = ws3.cell(row=r_der, column=c_s)
            cel_s.fill = fill_s
            cel_s.border = borde_datos
            cel_s.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
        r_der += 1

    # Tabla 4: Ventas por Categoría
    cat_nombres = graficos_kpi.get('categorias_nombres', [])
    cat_montos = graficos_kpi.get('categorias_montos', [])
    cat_pcts = graficos_kpi.get('categorias_pct', [])
    if cat_nombres:
        r_der += 1
        ws3.cell(row=r_der, column=5, value="4. Distribución de Ventas por Categoría").font = Font(
            name='Segoe UI', size=11, bold=True, color='3E2A1D'
        )
        r_der += 1
        _estilizar_cabecera_tabla(
            ws3, r_der, 5,
            [('Categoría', 'left'), ('Participación', 'center'), ('Recaudación ($ CLP)', 'right')],
            '3E2A1D',
        )
        r_der += 1
        for c_nom, c_mto, c_pct in zip(cat_nombres, cat_montos, cat_pcts):
            ws3.row_dimensions[r_der].height = 20
            bg_c = COLORES['fila_par'] if r_der % 2 == 0 else COLORES['fila_impar']
            fill_c = PatternFill(start_color=bg_c, end_color=bg_c, fill_type='solid')

            ws3.cell(row=r_der, column=5, value=sanear_celda_exportacion(c_nom)).alignment = Alignment(horizontal='left', vertical='center')

            cel_cp = ws3.cell(row=r_der, column=6, value=round(float(c_pct) / 100, 4))
            cel_cp.number_format = '0.0%'
            cel_cp.alignment = Alignment(horizontal='center', vertical='center')

            cel_cm = ws3.cell(row=r_der, column=7, value=int(round(c_mto)))
            cel_cm.number_format = '"$"#,##0'
            cel_cm.alignment = Alignment(horizontal='right', vertical='center')

            for col_c in range(5, 8):
                cel_cat = ws3.cell(row=r_der, column=col_c)
                cel_cat.fill = fill_c
                cel_cat.border = borde_datos
                cel_cat.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            r_der += 1

    # Tabla 5: Márgenes Brutos por Producto con Receta (debajo de ambos bloques)
    fila_inf = max(r_izq, r_der) + 1
    lista_margenes = datos_kpi.get('lista_margenes', [])
    if lista_margenes:
        ws3.cell(row=fila_inf, column=1, value="5. Márgenes Brutos por Producto (con Receta)").font = Font(
            name='Segoe UI', size=11, bold=True, color='7B4B2A'
        )
        fila_inf += 1
        _estilizar_cabecera_tabla(
            ws3, fila_inf, 1,
            [
                ('Producto', 'left'),
                ('Precio Venta ($)', 'right'),
                ('Costo Receta ($)', 'right'),
                ('Ganancia Bruta ($)', 'right'),
                ('Margen Bruto (%)', 'center'),
            ],
            '7B4B2A',
        )
        fila_inf += 1
        for item_m in lista_margenes:
            ws3.row_dimensions[fila_inf].height = 20
            bg_mg = COLORES['fila_par'] if fila_inf % 2 == 0 else COLORES['fila_impar']
            fill_mg = PatternFill(start_color=bg_mg, end_color=bg_mg, fill_type='solid')

            ws3.cell(row=fila_inf, column=1, value=sanear_celda_exportacion(item_m['producto'])).alignment = Alignment(horizontal='left', vertical='center')

            c_pv = ws3.cell(row=fila_inf, column=2, value=int(round(item_m['precio_venta'])))
            c_pv.number_format = '"$"#,##0'
            c_pv.alignment = Alignment(horizontal='right', vertical='center')

            c_ce = ws3.cell(row=fila_inf, column=3, value=int(round(item_m['costo_elaboracion'])))
            c_ce.number_format = '"$"#,##0'
            c_ce.alignment = Alignment(horizontal='right', vertical='center')

            c_gb = ws3.cell(row=fila_inf, column=4, value=int(round(item_m['ganancia_bruta'])))
            c_gb.number_format = '"$"#,##0;-"$"#,##0;"$"0'
            c_gb.alignment = Alignment(horizontal='right', vertical='center')

            c_mp = ws3.cell(row=fila_inf, column=5, value=round(float(item_m['margen_porcentaje']) / 100, 4))
            c_mp.number_format = '0.0%'
            c_mp.alignment = Alignment(horizontal='center', vertical='center')

            for col_mg in range(1, 6):
                cel_mg = ws3.cell(row=fila_inf, column=col_mg)
                cel_mg.fill = fill_mg
                cel_mg.border = borde_datos
                cel_mg.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            fila_inf += 1

    # Tabla 6: Costo Total de Adquisición por Molinera / Proveedor
    tabla_molineras = datos_kpi.get('tabla_molineras', [])
    if tabla_molineras:
        fila_inf += 1
        ws3.cell(row=fila_inf, column=1, value="6. Costo de Adquisición por Molinera / Proveedor").font = Font(
            name='Segoe UI', size=11, bold=True, color='3E2A1D'
        )
        fila_inf += 1
        _estilizar_cabecera_tabla(
            ws3, fila_inf, 1,
            [
                ('Molinera / Proveedor', 'left'),
                ('RUT', 'center'),
                ('Prom. Envase ($)', 'right'),
                ('Costo Flete ($)', 'right'),
                ('Costo Total Adq. ($)', 'right'),
            ],
            '3E2A1D',
        )
        fila_inf += 1
        for mol in tabla_molineras:
            ws3.row_dimensions[fila_inf].height = 20
            bg_ml = COLORES['fila_par'] if fila_inf % 2 == 0 else COLORES['fila_impar']
            fill_ml = PatternFill(start_color=bg_ml, end_color=bg_ml, fill_type='solid')

            ws3.cell(row=fila_inf, column=1, value=sanear_celda_exportacion(mol['proveedor'])).alignment = Alignment(horizontal='left', vertical='center')
            ws3.cell(row=fila_inf, column=2, value=mol.get('rut', 'N/A')).alignment = Alignment(horizontal='center', vertical='center')

            c_ps = ws3.cell(row=fila_inf, column=3, value=int(round(mol['promedio_saco'])))
            c_ps.number_format = '"$"#,##0'
            c_ps.alignment = Alignment(horizontal='right', vertical='center')

            c_fl = ws3.cell(row=fila_inf, column=4, value=int(round(mol['costo_flete'])))
            c_fl.number_format = '"$"#,##0'
            c_fl.alignment = Alignment(horizontal='right', vertical='center')

            c_ct = ws3.cell(row=fila_inf, column=5, value=int(round(mol['costo_total_adquisicion'])))
            c_ct.number_format = '"$"#,##0'
            c_ct.alignment = Alignment(horizontal='right', vertical='center')

            for col_ml in range(1, 6):
                cel_ml = ws3.cell(row=fila_inf, column=col_ml)
                cel_ml.fill = fill_ml
                cel_ml.border = borde_datos
                cel_ml.font = Font(name='Segoe UI', size=9.5, color=COLORES['texto_oscuro'])
            fila_inf += 1

    ws3.freeze_panes = "A4"
    _ajustar_anchos(ws3)

    salida = io.BytesIO()
    wb.save(salida)
    salida.seek(0)
    return salida.getvalue()