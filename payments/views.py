from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from transbank.webpay.webpay_plus.transaction import Transaction
from transbank.common.options import WebpayOptions
from transbank.common.integration_commerce_codes import IntegrationCommerceCodes
from transbank.common.integration_api_keys import IntegrationApiKeys
from transbank.common.integration_type import IntegrationType
from transbank.error.transbank_error import TransbankError
from tickets.models import TicketType, Ticket
from payments.models import PendingMPPayment, Transaction, TransactionDetail, PaymentMethod
from django.contrib import messages
from core.models import SiteSettings
import uuid
import logging
import json
import hashlib
import hmac
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import mercadopago
from django.conf import settings as django_settings
from django.db import transaction as db_transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.http import HttpResponse, JsonResponse

logger = logging.getLogger(__name__)


# =====================================================================
# WEBPAY PLUS (sin cambios)
# =====================================================================

def get_transaction_handler():
    options = WebpayOptions(
        commerce_code=IntegrationCommerceCodes.WEBPAY_PLUS,
        api_key=IntegrationApiKeys.WEBPAY,
        integration_type=IntegrationType.TEST
    )
    return Transaction(options)


@login_required
def webpay_init(request):
    cart = request.session.get('cart', {})
    if not cart:
        messages.error(request, "El carrito está vacío.")
        return redirect('/')

    amount = 0
    for tt_id, qty in cart.items():
        qty = int(qty)
        if qty > 0:
            tt = get_object_or_404(TicketType, id=tt_id)
            if tt.quantity_available < qty:
                messages.error(request, f"Boletos agotados para {tt.name}.")
                return redirect('event_detail', pk=tt.event.id)
            amount += int(tt.price) * qty

    buy_order = str(uuid.uuid4())[:25]
    session_id = str(request.user.id)
    return_url = request.build_absolute_uri('/payments/webpay/return/')

    try:
        tx = get_transaction_handler()
        response = tx.create(buy_order, session_id, amount, return_url)
        return render(request, 'payments/webpay_redirect.html', {'response': response})
    except TransbankError:
        messages.error(request, "Error al inicializar Webpay.")
        return redirect('/')


@login_required
def webpay_return(request):
    token = request.GET.get('token_ws') or request.POST.get('token_ws')
    if not token:
        messages.error(request, "Pago cancelado o token no recibido.")
        return redirect('/')

    try:
        tx = get_transaction_handler()
        response = tx.commit(token)
        if response.get('status') == 'AUTHORIZED':
            cart = request.session.get('cart', {})
            if cart:
                pm, _ = PaymentMethod.objects.get_or_create(name='Webpay Plus')
                # Calcular total
                total_amount = sum(TicketType.objects.get(id=tt_id).price * int(qty) for tt_id, qty in cart.items() if int(qty) > 0)
                
                # Crear transacción
                transaction = Transaction.objects.create(
                    user=request.user,
                    payment_method=pm,
                    amount=total_amount,
                    status='COMPLETED'
                )

                created_tickets = []
                for tt_id, qty in cart.items():
                    qty = int(qty)
                    if qty > 0:
                        tt = TicketType.objects.get(id=tt_id)
                        # Crear Detalle de Transacción
                        TransactionDetail.objects.create(
                            transaction=transaction,
                            ticket_type=tt,
                            quantity=qty,
                            price=tt.price
                        )
                        # Crear Tickets físicos
                        for _ in range(qty):
                            ticket = Ticket.objects.create(ticket_type=tt, buyer=request.user, transaction=transaction)
                            created_tickets.append(ticket)
                        
                        tt.quantity_available -= qty
                        tt.save()
                
                request.session.pop('cart', None)
                request.session.pop('checkout_event_id', None)
                messages.success(request, "Pago exitoso con Webpay Plus.")
                if created_tickets:
                    return redirect('ticket_success', ticket_id=created_tickets[0].id)
                else:
                    return redirect('my_tickets')

        messages.error(request, "El pago ha sido rechazado.")
        return redirect('/')
    except TransbankError:
        messages.error(request, "Error en transacción (abortada).")
        return redirect('/')


# =====================================================================
# CRYPTO / WEB3 (sin cambios)
# =====================================================================

@login_required
def crypto_init(request):
    cart = request.session.get('cart', {})
    if not cart:
        messages.error(request, "El carrito está vacío.")
        return redirect('/')

    # Solo para renderizar algo relacionado al evento (asumimos el primer ticket_type)
    first_tt = None
    for tt_id, qty in cart.items():
        if int(qty) > 0:
            first_tt = TicketType.objects.get(id=tt_id)
            break
            
    if not first_tt:
        return redirect('/')
        
    return render(request, 'payments/crypto_payment.html', {'ticket_type': first_tt})


@login_required
def crypto_success(request):
    import random
    if random.choice([True, True, False]):
        cart = request.session.get('cart', {})
        if cart:
            pm, _ = PaymentMethod.objects.get_or_create(name='Crypto')
            total_amount = sum(TicketType.objects.get(id=tt_id).price * int(qty) for tt_id, qty in cart.items() if int(qty) > 0)
            
            transaction = Transaction.objects.create(
                user=request.user,
                payment_method=pm,
                amount=total_amount,
                status='COMPLETED'
            )

            created_tickets = []
            for tt_id, qty in cart.items():
                qty = int(qty)
                if qty > 0:
                    tt = TicketType.objects.get(id=tt_id)
                    TransactionDetail.objects.create(
                        transaction=transaction,
                        ticket_type=tt,
                        quantity=qty,
                        price=tt.price
                    )
                    for _ in range(qty):
                        ticket = Ticket.objects.create(ticket_type=tt, buyer=request.user, transaction=transaction)
                        created_tickets.append(ticket)
                    
                    tt.quantity_available -= qty
                    tt.save()
            
            request.session.pop('cart', None)
            request.session.pop('checkout_event_id', None)
            messages.success(request, "Pago en Criptomonedas confirmado en la red.")
            if created_tickets:
                return redirect('ticket_success', ticket_id=created_tickets[0].id)
            else:
                return redirect('my_tickets')
    messages.error(request, "Pago en cripto no detectado o fallido.")
    return redirect('/')


# =====================================================================
# MERCADO PAGO — Checkout Pro
# =====================================================================

MP_CURRENCY = 'CLP'
MP_RESERVATION_MINUTES = 15


class MPInventoryUnavailable(Exception):
    pass


def _get_mp_sdk():
    """Retorna una instancia configurada del SDK de Mercado Pago."""
    return mercadopago.SDK(django_settings.MERCADOPAGO_ACCESS_TOKEN)


def _active_mp_reservations(ticket_type_ids, now=None, exclude_pending_id=None):
    reservations = {ticket_type_id: 0 for ticket_type_id in ticket_type_ids}
    if not reservations:
        return reservations

    payments = PendingMPPayment.objects.filter(
        processed=False,
        reservation_expires_at__gt=now or timezone.now(),
    )
    if exclude_pending_id:
        payments = payments.exclude(pk=exclude_pending_id)

    for cart in payments.values_list('cart_data', flat=True):
        if not isinstance(cart, dict):
            continue
        for ticket_type_id, quantity in cart.items():
            try:
                ticket_type_id = int(ticket_type_id)
                quantity = int(quantity)
            except (TypeError, ValueError):
                continue
            if ticket_type_id in reservations and quantity > 0:
                reservations[ticket_type_id] += quantity
    return reservations


def _reserve_mp_inventory(user, preference_id, cart, external_reference, amount, expires_at):
    ticket_type_ids = sorted(int(ticket_type_id) for ticket_type_id in cart)
    with db_transaction.atomic():
        ticket_types = list(
            TicketType.objects.select_for_update()
            .filter(pk__in=ticket_type_ids)
            .order_by('pk')
        )
        if len(ticket_types) != len(ticket_type_ids):
            raise MPInventoryUnavailable("Uno de los tipos de boleto ya no está disponible.")

        reserved = _active_mp_reservations(ticket_type_ids)
        ticket_types_by_id = {ticket_type.id: ticket_type for ticket_type in ticket_types}
        for ticket_type_id, quantity in cart.items():
            ticket_type = ticket_types_by_id[int(ticket_type_id)]
            if ticket_type.quantity_available - reserved[ticket_type.id] < quantity:
                raise MPInventoryUnavailable(
                    f"Boletos agotados o reservados temporalmente para '{ticket_type.name}'."
                )

        return PendingMPPayment.objects.create(
            preference_id=preference_id,
            user=user,
            cart_data=cart,
            external_reference=external_reference,
            amount=amount,
            reservation_expires_at=expires_at,
        )


def _validate_approved_mp_payment(payment, pending, expected_payment_id=None):
    if payment.get('status') != 'approved':
        raise ValueError("Mercado Pago aún no confirma el pago.")
    if str(payment.get('external_reference') or '') != pending.external_reference:
        raise ValueError("La referencia externa del pago no coincide.")
    provider_preference_id = payment.get('preference_id')
    if provider_preference_id and str(provider_preference_id) != pending.preference_id:
        logger.warning(
            "MP payment preference differs from the local preference; "
            "the verified external reference matched."
        )
    if payment.get('currency_id') != MP_CURRENCY:
        raise ValueError("La moneda del pago no coincide.")

    try:
        payment_amount = Decimal(str(payment.get('transaction_amount')))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("Mercado Pago devolvió un monto inválido.")
    if payment_amount != pending.amount:
        raise ValueError("El monto del pago no coincide con la compra.")

    payment_id = payment.get('id')
    if not payment_id:
        raise ValueError("Mercado Pago no devolvió el identificador del pago.")
    if expected_payment_id and str(payment_id) != str(expected_payment_id):
        raise ValueError("El identificador del pago no coincide.")
    return str(payment_id)


def _create_ticket_from_pending(pending: PendingMPPayment, mp_payment_id: str):
    with db_transaction.atomic():
        pending = PendingMPPayment.objects.select_for_update().get(pk=pending.pk)
        if pending.processed:
            logger.info("MP: pago %s ya procesado", pending.preference_id)
            return None

        cart = pending.cart_data
        if not isinstance(cart, dict) or not cart:
            raise ValueError("El carrito guardado está vacío.")

        ticket_type_ids = sorted(int(ticket_type_id) for ticket_type_id in cart)
        ticket_types = list(
            TicketType.objects.select_for_update()
            .filter(pk__in=ticket_type_ids)
            .order_by('pk')
        )
        if len(ticket_types) != len(ticket_type_ids):
            raise ValueError("Uno de los tipos de boleto ya no está disponible.")

        reserved = _active_mp_reservations(
            ticket_type_ids,
            exclude_pending_id=pending.pk,
        )
        ticket_types_by_id = {ticket_type.id: ticket_type for ticket_type in ticket_types}
        for ticket_type_id, raw_quantity in cart.items():
            quantity = int(raw_quantity)
            ticket_type = ticket_types_by_id[int(ticket_type_id)]
            if quantity <= 0 or ticket_type.quantity_available - reserved[ticket_type.id] < quantity:
                raise MPInventoryUnavailable(
                    f"No quedan suficientes boletos '{ticket_type.name}' para completar el pago."
                )

        payment_method, _ = PaymentMethod.objects.get_or_create(name='Mercado Pago')
        transaction_record = Transaction.objects.create(
            user=pending.user,
            payment_method=payment_method,
            amount=pending.amount,
            status='COMPLETED',
        )

        created_tickets = []
        for ticket_type_id, raw_quantity in cart.items():
            quantity = int(raw_quantity)
            ticket_type = ticket_types_by_id[int(ticket_type_id)]
            TransactionDetail.objects.create(
                transaction=transaction_record,
                ticket_type=ticket_type,
                quantity=quantity,
                price=ticket_type.price,
            )
            for _ in range(quantity):
                created_tickets.append(Ticket.objects.create(
                    ticket_type=ticket_type,
                    buyer=pending.user,
                    transaction=transaction_record,
                ))
            ticket_type.quantity_available -= quantity
            ticket_type.save(update_fields=['quantity_available'])

        pending.processed = True
        pending.mp_payment_id = str(mp_payment_id)
        pending.save(update_fields=['processed', 'mp_payment_id'])

        logger.info(
            "MP: %d tickets creados para preferencia %s",
            len(created_tickets),
            pending.preference_id,
        )
        return created_tickets[0] if created_tickets else None


def _pending_order_for_mp_payment(payment):
    external_reference = payment.get('external_reference')
    if external_reference:
        pending = PendingMPPayment.objects.filter(
            external_reference=external_reference,
        ).first()
        if pending:
            return pending

    preference_id = payment.get('preference_id')
    if preference_id:
        return PendingMPPayment.objects.filter(preference_id=preference_id).first()
    return None


@login_required
def mercadopago_init(request):
    """
    Crea una preferencia de pago en Mercado Pago (Checkout Pro) con múltiples items.
    """
    cart = request.session.get('cart', {})
    if not isinstance(cart, dict) or not cart:
        messages.error(request, "El carrito está vacío.")
        return redirect('/')

    success_url = request.build_absolute_uri('/payments/mp/success/')
    failure_url = request.build_absolute_uri('/payments/mp/failure/')
    pending_url = request.build_absolute_uri('/payments/mp/pending/')

    items = []
    normalized_cart = {}
    ticket_types_by_id = {}
    total_amount = Decimal('0')
    try:
        for ticket_type_id, raw_quantity in cart.items():
            quantity = int(raw_quantity)
            if quantity < 0:
                raise ValueError("La cantidad de boletos no es válida.")
            if quantity == 0:
                continue
            ticket_type = get_object_or_404(TicketType, id=ticket_type_id)
            normalized_cart[str(ticket_type.id)] = quantity
            ticket_types_by_id[ticket_type.id] = ticket_type
            items.append({
                "id": str(ticket_type.id),
                "title": f"{ticket_type.event.title} — {ticket_type.name}",
                "quantity": quantity,
                "unit_price": float(ticket_type.price),
                "currency_id": MP_CURRENCY,
                "description": f"Boleto para {ticket_type.event.title}",
            })
            total_amount += ticket_type.price * quantity
    except (TypeError, ValueError):
        messages.error(request, "El carrito contiene cantidades inválidas.")
        return redirect('/')

    if not items:
        messages.error(request, "El carrito está vacío.")
        return redirect('/')

    reserved = _active_mp_reservations(ticket_types_by_id)
    for ticket_type_id, quantity in normalized_cart.items():
        ticket_type = ticket_types_by_id[int(ticket_type_id)]
        if ticket_type.quantity_available - reserved[ticket_type.id] < quantity:
            messages.error(
                request,
                f"Boletos agotados o reservados temporalmente para '{ticket_type.name}'.",
            )
            return redirect('event_detail', pk=ticket_type.event_id)

    # La retención dura lo mismo que la ventana de pago de Checkout Pro.
    reservation_started_at = timezone.now()
    reservation_expires_at = reservation_started_at + timedelta(minutes=MP_RESERVATION_MINUTES)
    external_reference = f"tk-{uuid.uuid4().hex}"

    preference_data = {
        "items": items,
        "payer": {
            "name": request.user.first_name or request.user.username,
            "surname": request.user.last_name or "",
            "email": request.user.email,
        },
        "back_urls": {
            "success": success_url,
            "failure": failure_url,
            "pending": pending_url,
        },
        "payment_methods": {
            "installments": 1,
            "default_installments": 1,
            "excluded_payment_types": [
                {"id": "ticket"},
                {"id": "atm"},
            ],
        },
        "binary_mode": True,
        "external_reference": external_reference,
        "statement_descriptor": "TIKETERA",
        "expires": True,
        "expiration_date_from": reservation_started_at.isoformat(),
        "expiration_date_to": reservation_expires_at.isoformat(),
    }

    # auto_return solo funciona con URLs públicas (no localhost)
    if not django_settings.DEBUG:
        preference_data["auto_return"] = "approved"

    try:
        preference_response = _get_mp_sdk().preference().create(preference_data)
        http_status = preference_response.get("status")
        preference = preference_response.get("response", {})

        if http_status not in (200, 201):
            logger.error("MP preference creation failed (status=%s): %s", http_status, preference)
            messages.error(request, "Error al conectar con Mercado Pago. Intenta de nuevo.")
            return redirect('event_detail', pk=next(iter(ticket_types_by_id.values())).event_id)

        preference_id = preference.get('id')
        init_point = preference.get('init_point')
        if not preference_id or not init_point:
            logger.error("MP preference response is missing id or init_point: %s", preference)
            messages.error(request, "Mercado Pago no devolvió una preferencia válida.")
            return redirect('/')

        _reserve_mp_inventory(
            request.user,
            preference_id,
            normalized_cart,
            external_reference,
            total_amount,
            reservation_expires_at,
        )

        request.session['mp_preference_id'] = preference_id
        first_tt = TicketType.objects.get(id=next(iter(normalized_cart)))

        return render(request, 'payments/mercadopago_redirect.html', {
            'init_point': init_point,
            'ticket_type': first_tt,
            'preference_id': preference_id,
            'mp_public_key': django_settings.MERCADOPAGO_PUBLIC_KEY,
        })

    except MPInventoryUnavailable as e:
        logger.info("MP inventory reservation rejected: %s", e)
        messages.error(request, str(e))
        return redirect('event_detail', pk=next(iter(ticket_types_by_id.values())).event_id)
    except Exception as e:
        logger.exception("Error inesperado al crear preferencia MP: %s", e)
        messages.error(request, "Error inesperado con Mercado Pago.")
        return redirect('/')


@login_required
def mercadopago_success(request):
    payment_id = request.GET.get('payment_id') or request.GET.get('collection_id')
    preference_id = request.GET.get('preference_id') or request.session.get('mp_preference_id')
    pending = None
    if preference_id:
        pending = PendingMPPayment.objects.filter(
            preference_id=preference_id,
            user=request.user,
        ).first()
    if not pending:
        external_reference = request.GET.get('external_reference')
        if external_reference:
            pending = PendingMPPayment.objects.filter(
                user=request.user,
                external_reference=external_reference,
            ).first()

    if not pending:
        messages.error(request, "No se encontró una compra pendiente para esta cuenta.")
        return redirect('/')
    if pending.processed:
        return redirect('my_tickets')
    if request.GET.get('status') in ('pending', 'in_process'):
        messages.info(request, "Tu pago está pendiente de acreditación.")
        return redirect('mercadopago_pending')
    if request.GET.get('status') in ('rejected', 'cancelled'):
        messages.error(request, "El pago no fue aprobado.")
        return redirect('mercadopago_failure')
    if not payment_id:
        messages.info(request, "Estamos esperando la confirmación de Mercado Pago.")
        return redirect('mercadopago_pending')

    try:
        payment_response = _get_mp_sdk().payment().get(payment_id)
        if payment_response.get('status') != 200:
            logger.error("MP payment lookup failed: %s", payment_response.get('status'))
            messages.info(request, "No pudimos verificar el pago todavía.")
            return redirect('mercadopago_pending')

        payment = payment_response.get('response', {})
        if payment.get('status') != 'approved':
            if payment.get('status') in ('pending', 'in_process'):
                messages.info(request, "Tu pago está pendiente de acreditación.")
                return redirect('mercadopago_pending')
            messages.error(request, "El pago no fue aprobado.")
            return redirect('mercadopago_failure')

        mp_payment_id = _validate_approved_mp_payment(payment, pending, payment_id)
        ticket = _create_ticket_from_pending(pending, mp_payment_id)
        request.session.pop('cart', None)
        request.session.pop('mp_preference_id', None)
        request.session.pop('checkout_event_id', None)
        messages.success(request, "¡Pago aprobado con Mercado Pago!")
        if ticket:
            return redirect('ticket_success', ticket_id=ticket.id)
        return redirect('my_tickets')
    except ValueError as e:
        logger.warning("MP callback payment validation failed: %s", e)
        messages.info(
            request,
            "Mercado Pago informa un pago, pero aún no pudimos asociarlo a tu compra. "
            "Tu pedido sigue pendiente de verificación.",
        )
        return redirect('mercadopago_pending')
    except Exception as e:
        logger.exception("Error verificando pago desde callback MP: %s", e)
        messages.error(request, "Error procesando tu compra.")
        return redirect('/')


@login_required
def mercadopago_failure(request):
    """Retorno de MP con pago rechazado."""
    return render(request, 'payments/mercadopago_failure.html')


@login_required
def mercadopago_pending(request):
    """Retorno de MP con pago pendiente."""
    return render(request, 'payments/mercadopago_pending.html')


@login_required
def mercadopago_verify(request):
    preference_id = request.session.get('mp_preference_id')

    pending = None
    if preference_id:
        pending = PendingMPPayment.objects.filter(
            preference_id=preference_id,
            user=request.user,
        ).first()

    if not pending:
        pending = PendingMPPayment.objects.filter(
            user=request.user, processed=False
        ).order_by('-created_at').first()
        if pending:
            preference_id = pending.preference_id

    if not pending:
        return JsonResponse({'status': 'error', 'message': 'No hay pago pendiente.'}, status=400)

    if pending and pending.processed:
        # Ya está procesado, redirigimos genéricamente
        return JsonResponse({
            'status': 'approved',
            'redirect': '/tickets/mis-boletos/'
        })

    try:
        search_resp = _get_mp_sdk().payment().search({
            "external_reference": pending.external_reference,
            "sort": "date_created",
            "criteria": "desc",
        })
        if search_resp.get('status') != 200:
            search_error = search_resp.get('response', {})
            search_message = search_error.get('message') if isinstance(search_error, dict) else None
            logger.error(
                "MP payment search failed (status=%s, message=%s)",
                search_resp.get('status'),
                search_message,
            )
            return JsonResponse(
                {'status': 'error', 'message': 'Mercado Pago no pudo consultar el pago.'},
                status=502,
            )

        approved_payment = next((
            payment for payment in search_resp.get('response', {}).get('results', [])
            if payment.get('status') == 'approved'
            and payment.get('external_reference') == pending.external_reference
        ), None)

        if approved_payment:
            _validate_approved_mp_payment(approved_payment, pending)
            ticket = _create_ticket_from_pending(
                pending,
                str(approved_payment.get('id')),
            )
            request.session.pop('cart', None)
            request.session.pop('mp_preference_id', None)
            request.session.pop('checkout_event_id', None)

            return JsonResponse({
                'status': 'approved',
                'redirect': f'/tickets/success/{ticket.id}/' if ticket else '/tickets/mis-boletos/'
            })
        return JsonResponse({
            'status': 'pending',
            'message': 'Pago aún no confirmado por Mercado Pago.'
        })
    except ValueError as e:
        logger.warning("MP payment verification rejected: %s", e)
        return JsonResponse({'status': 'error', 'message': str(e)}, status=409)
    except Exception as e:
        logger.exception("Error en mercadopago_verify: %s", e)
        return JsonResponse({'status': 'error', 'message': 'Error al verificar el pago.'}, status=502)


def _webhook_resource_id(request, body):
    data = body.get('data')
    body_id = data.get('id') if isinstance(data, dict) else None
    query_id = request.GET.get('data.id') or request.GET.get('id')
    if body_id and query_id and str(body_id) != str(query_id):
        return None
    return query_id or body_id


def _valid_mp_webhook_signature(request, resource_id):
    secret = django_settings.MERCADOPAGO_WEBHOOK_SECRET
    if not secret:
        return None

    signature_header = request.META.get('HTTP_X_SIGNATURE', '')
    request_id = request.META.get('HTTP_X_REQUEST_ID', '')
    signature_parts = {}
    for part in signature_header.split(','):
        key, separator, value = part.strip().partition('=')
        if separator:
            signature_parts[key] = value
    timestamp = signature_parts.get('ts')
    signature = signature_parts.get('v1')
    if not timestamp or not signature or not request_id or not resource_id:
        return False

    manifest = f"id:{str(resource_id).lower()};request-id:{request_id};ts:{timestamp};"
    expected_signature = hmac.new(
        secret.encode('utf-8'),
        manifest.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_signature, signature)


@csrf_exempt
def mercadopago_webhook(request):
    if request.method != 'POST':
        return HttpResponse(status=405)
    if not django_settings.MERCADOPAGO_WEBHOOK_SECRET:
        logger.error("MERCADOPAGO_WEBHOOK_SECRET is not configured.")
        return HttpResponse(status=503)

    try:
        body = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        return HttpResponse(status=400)
    if not isinstance(body, dict):
        return HttpResponse(status=400)

    resource_id = _webhook_resource_id(request, body)
    if not resource_id:
        return HttpResponse(status=400)
    if not _valid_mp_webhook_signature(request, resource_id):
        logger.warning("Rejected Mercado Pago webhook with invalid signature.")
        return HttpResponse(status=401)

    topic = body.get('type') or request.GET.get('type') or request.GET.get('topic', '')
    if topic not in ('payment', 'merchant_order', 'topic_merchant_order_wh'):
        return HttpResponse(status=200)

    try:
        sdk = _get_mp_sdk()
        if topic == 'payment':
            payment_ids = [resource_id]
        else:
            order_response = sdk.merchant_order().get(resource_id)
            order_status = order_response.get('status')
            if order_status == 404:
                logger.warning("MP webhook references unknown merchant order %s.", resource_id)
                return HttpResponse(status=200)
            if order_status != 200:
                logger.error("MP merchant order lookup failed: %s", order_status)
                return HttpResponse(status=502)
            order = order_response.get('response', {})
            payment_ids = [
                str(payment.get('id'))
                for payment in order.get('payments', [])
                if payment.get('id')
            ]

        for payment_id in payment_ids:
            payment_response = sdk.payment().get(payment_id)
            payment_lookup_status = payment_response.get('status')
            if payment_lookup_status == 404:
                logger.warning("MP webhook references unknown payment %s.", payment_id)
                continue
            if payment_lookup_status != 200:
                logger.error("MP webhook payment lookup failed: %s", payment_lookup_status)
                return HttpResponse(status=502)

            payment = payment_response.get('response', {})
            if payment.get('status') != 'approved':
                continue

            pending = _pending_order_for_mp_payment(payment)
            if not pending:
                logger.info("MP webhook payment %s has no local pending order.", payment_id)
                continue

            try:
                verified_payment_id = _validate_approved_mp_payment(
                    payment,
                    pending,
                    payment_id,
                )
            except ValueError:
                logger.exception("MP webhook payment does not match pending order.")
                continue

            _create_ticket_from_pending(pending, verified_payment_id)
        return HttpResponse(status=200)
    except Exception:
        logger.exception("Error procesando webhook de Mercado Pago.")
        return HttpResponse(status=500)
