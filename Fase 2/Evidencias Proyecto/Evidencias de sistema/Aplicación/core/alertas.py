from decimal import Decimal
from django.db.models import F
from django.utils import timezone
from django.contrib import messages
from .models import Insumo, Producto, Notificacion
from .recetas import detalle_costo

# Umbral de rentabilidad mínima deseada para los productos (30%)
MARGEN_MINIMO_DESEADO = 30.0


def _fmt_stock(valor):
    """Formatea cantidades eliminando decimales innecesarios: 0.00 -> '0', 1.00 -> '1', 2.50 -> '2,5'."""
    numero = Decimal(str(valor if valor is not None else 0))
    if numero == 0:
        return '0'
    texto = format(numero.normalize(), 'f')
    if '.' in texto:
        texto = texto.rstrip('0').rstrip('.')
    return texto.replace('.', ',')


def verificar_y_generar_alertas_stock(request=None):
    """
    Revisa todo el inventario (Insumos y Productos) y evalúa márgenes de rentabilidad
    según recetas para generar, actualizar o limpiar alertas automáticamente.
    Si recibe un 'request', también emite notificaciones tipo 'toast/messages' en tiempo real.
    """
    ahora = timezone.now()

    # ------------------------------------------------------------------
    # 1. MATERIAS PRIMAS / INSUMOS (Sin Stock y Stock Crítico)
    # ------------------------------------------------------------------
    insumos_criticos = Insumo.objects.filter(stock_actual__lte=F('stock_minimo'))
    ids_insumos_criticos = list(insumos_criticos.values_list('id', flat=True))

    # Limpia las alertas de insumos que ya fueron repuestos por encima del mínimo
    Notificacion.objects.filter(tipo='INSUMO', insumo__isnull=False).exclude(
        insumo_id__in=ids_insumos_criticos
    ).delete()

    for insumo in insumos_criticos:
        stock_fmt = _fmt_stock(insumo.stock_actual)
        min_fmt = _fmt_stock(insumo.stock_minimo)
        sin_stock = insumo.stock_actual <= 0

        if sin_stock:
            titulo = f"Insumo Sin Stock: {insumo.nombre}"
            mensaje = (
                f"El insumo {insumo.nombre} ({insumo.codigo}) se quedó sin existencias "
                f"(0 {insumo.unidad}; mínimo configurado: {min_fmt})."
            )
            toast_msg = f"Insumo Sin Stock: {insumo.nombre} ({insumo.codigo}) llegó a 0 {insumo.unidad}."
        else:
            titulo = f"Stock Crítico: {insumo.nombre}"
            mensaje = (
                f"El insumo {insumo.nombre} ({insumo.codigo}) ha bajado a "
                f"{stock_fmt} {insumo.unidad} (mínimo configurado: {min_fmt})."
            )
            toast_msg = f"Alerta de Inventario: {insumo.nombre} en nivel crítico ({stock_fmt} {insumo.unidad})."

        alerta_actual = Notificacion.objects.filter(insumo=insumo, tipo='INSUMO').first()
        if not alerta_actual:
            Notificacion.objects.create(
                tipo='INSUMO',
                titulo=titulo,
                mensaje=mensaje,
                insumo=insumo,
                fecha_creacion=ahora,
                leida=False,
            )
            if request:
                (messages.error if sin_stock else messages.warning)(request, toast_msg)
        elif alerta_actual.titulo != titulo or alerta_actual.mensaje != mensaje:
            alerta_actual.titulo = titulo
            alerta_actual.mensaje = mensaje
            alerta_actual.fecha_creacion = ahora
            alerta_actual.leida = False
            alerta_actual.save(update_fields=['titulo', 'mensaje', 'fecha_creacion', 'leida'])
            if request:
                (messages.error if sin_stock else messages.warning)(request, toast_msg)

    # ------------------------------------------------------------------
    # 2. PRODUCTOS DE CATÁLOGO (Sin Stock y Stock Crítico)
    # ------------------------------------------------------------------
    productos_criticos = Producto.objects.filter(activo=True, stock__lte=F('stock_critico'))
    ids_prod_criticos = list(productos_criticos.values_list('id', flat=True))

    # Limpia alertas de productos que ya tienen stock saludable
    Notificacion.objects.filter(tipo='PRODUCTO').exclude(producto_id__in=ids_prod_criticos).delete()

    for prod in productos_criticos:
        stock_fmt = _fmt_stock(prod.stock)
        min_fmt = _fmt_stock(prod.stock_critico)
        sin_stock = prod.stock <= 0

        if sin_stock:
            titulo = f"Producto Agotado (Sin Stock): {prod.nombre}"
            mensaje = (
                f"No queda stock disponible de {prod.nombre} en vitrina "
                f"(0 {prod.unidad_medida}; mínimo configurado: {min_fmt})."
            )
            toast_msg = f"Producto Agotado: {prod.nombre} se quedó sin stock (0 {prod.unidad_medida})."
        else:
            titulo = f"Stock Bajo en Vitrina: {prod.nombre}"
            mensaje = (
                f"Quedan solo {stock_fmt} {prod.unidad_medida} de {prod.nombre} "
                f"(mínimo configurado: {min_fmt})."
            )
            toast_msg = f"Alerta de Producto: Queda poco stock de {prod.nombre} ({stock_fmt} {prod.unidad_medida})."

        alerta_actual = Notificacion.objects.filter(producto=prod, tipo='PRODUCTO').first()
        if not alerta_actual:
            Notificacion.objects.create(
                tipo='PRODUCTO',
                titulo=titulo,
                mensaje=mensaje,
                producto=prod,
                fecha_creacion=ahora,
                leida=False,
            )
            if request:
                (messages.error if sin_stock else messages.warning)(request, toast_msg)
        elif alerta_actual.titulo != titulo or alerta_actual.mensaje != mensaje:
            alerta_actual.titulo = titulo
            alerta_actual.mensaje = mensaje
            alerta_actual.fecha_creacion = ahora
            alerta_actual.leida = False
            alerta_actual.save(update_fields=['titulo', 'mensaje', 'fecha_creacion', 'leida'])
            if request:
                (messages.error if sin_stock else messages.warning)(request, toast_msg)

    # ------------------------------------------------------------------
    # 3. MARGEN DE GANANCIA Y RENTABILIDAD (HU-EP002-005 / CP-036)
    # ------------------------------------------------------------------
    productos_activos = Producto.objects.filter(activo=True)
    ids_prod_bajo_margen = []

    for prod in productos_activos:
        detalle = detalle_costo(prod)
        costo_prod = detalle['costo']
        margen_actual = detalle['margen']

        # Solo evalúa productos que tengan precio, receta con ingredientes y margen calculable
        if prod.precio > 0 and costo_prod > 0 and margen_actual is not None:
            margen_val = float(margen_actual)

            if margen_val < MARGEN_MINIMO_DESEADO:
                ids_prod_bajo_margen.append(prod.id)
                alerta_actual = Notificacion.objects.filter(producto=prod, tipo='MERCADO').first()
                costo_fmt = f"${costo_prod:,.0f}".replace(',', '.')
                mensaje_alerta = (
                    f"El margen neto de {prod.nombre} cayó a {margen_val:.1f}% "
                    f"(mínimo deseado: {MARGEN_MINIMO_DESEADO:.0f}%). "
                    f"Costo de elaboración: {costo_fmt}. Se sugiere revisar el precio de venta o costos de insumos."
                )

                if not alerta_actual:
                    Notificacion.objects.create(
                        tipo='MERCADO',
                        titulo=f"Bajo Margen de Ganancia: {prod.nombre}",
                        mensaje=mensaje_alerta,
                        producto=prod,
                        fecha_creacion=ahora,
                        leida=False
                    )
                    if request:
                        messages.warning(
                            request,
                            f"Alerta de Margen: El producto {prod.nombre} registra una rentabilidad reducida del {margen_val:.1f}%"
                        )
                elif alerta_actual.mensaje != mensaje_alerta:
                    # Solo reactiva la campana y lanza el toast si el costo o el margen realmente cambiaron
                    alerta_actual.mensaje = mensaje_alerta
                    alerta_actual.fecha_creacion = ahora
                    alerta_actual.leida = False
                    alerta_actual.save(update_fields=['mensaje', 'fecha_creacion', 'leida'])
                    if request:
                        messages.warning(
                            request,
                            f"Alerta de Margen: El producto {prod.nombre} registra una rentabilidad reducida del {margen_val:.1f}%"
                        )

    # Limpia alertas de margen de productos que recuperaron rentabilidad o quedaron sin receta/inactivos
    Notificacion.objects.filter(tipo='MERCADO').exclude(producto_id__in=ids_prod_bajo_margen).delete()