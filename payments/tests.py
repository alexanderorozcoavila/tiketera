"""
Tests para la pasarela Mercado Pago en el proyecto Tiketera.

Cubre:
  - Inicialización de preferencia (éxito y error SDK)
  - Callbacks de retorno: approved, pending, failure
  - Protección: stock agotado, autenticación requerida
  - Webhook IPN
  - Integración: routing desde buy_ticket + Webpay/Crypto sin cambios

Los tests mockean el SDK de Mercado Pago para ser completamente
independientes de la red y de las credenciales reales.
"""

from django.test import TestCase, Client
from django.test import override_settings
from django.urls import reverse
from django.contrib.auth import get_user_model
from unittest.mock import patch, MagicMock
from tickets.models import TicketType, Ticket
from payments.models import PendingMPPayment
from events.models import Event, Venue, Category
from django.utils import timezone
from datetime import timedelta
import hashlib
import hmac
import json

User = get_user_model()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_mp_preference_response(preference_id='TEST-PREF-123', status=201):
    """Construye una respuesta de preferencia MP simulada."""
    return {
        'status': status,
        'response': {
            'id': preference_id,
            'init_point': 'https://www.mercadopago.com.ar/checkout/v1/redirect?pref_id=TEST-PREF-123',
            'sandbox_init_point': 'https://sandbox.mercadopago.com.ar/checkout/v1/redirect?pref_id=TEST-PREF-123',
        }
    }


def make_mp_payment_response(pending, payment_id='PAY-001', **overrides):
    payment = {
        'id': payment_id,
        'status': 'approved',
        'preference_id': pending.preference_id,
        'external_reference': pending.external_reference,
        'transaction_amount': str(pending.amount),
        'currency_id': 'CLP',
    }
    payment.update(overrides)
    return {'status': 200, 'response': payment}


def webhook_signature(resource_id, request_id='request-123', timestamp='1700000000',
                      secret='webhook-test-secret'):
    manifest = f"id:{str(resource_id).lower()};request-id:{request_id};ts:{timestamp};"
    signature = hmac.new(
        secret.encode('utf-8'),
        manifest.encode('utf-8'),
        hashlib.sha256,
    ).hexdigest()
    return f"ts={timestamp},v1={signature}", request_id


def create_test_fixtures(username='testmp', email=None):
    """
    Crea un conjunto de fixtures (usuario, venue, category, event, ticket_type)
    respetando todos los NOT NULL del modelo.
    """
    email = email or f'{username}@example.com'
    user = User.objects.create_user(
        username=username,
        email=email,
        password='testpass123',
        first_name='Test',
        last_name='User',
    )
    venue = Venue.objects.create(
        name='Estadio Test',
        address='Av. Principal 123',
        capacity=5000,
    )
    category = Category.objects.create(name='Música')
    event = Event.objects.create(
        title='Concierto de Prueba',
        description='Descripción del concierto de prueba.',
        date_time='2030-12-31 20:00:00',
        venue=venue,
        category=category,
        organizer=user,
        is_published=True,
    )
    ticket_type = TicketType.objects.create(
        event=event,
        name='General',
        price=15000,
        quantity_available=10,
    )
    return user, venue, category, event, ticket_type


# ---------------------------------------------------------------------------
# Tests: mercadopago_init
# ---------------------------------------------------------------------------

class MercadoPagoInitViewTests(TestCase):
    """Tests para la vista mercadopago_init."""

    def setUp(self):
        self.client = Client()
        (self.user, self.venue, self.category,
         self.event, self.ticket_type) = create_test_fixtures('mpinit')

    def test_init_requires_login(self):
        """Usuarios no autenticados son redirigidos al login."""
        url = reverse('mercadopago_init')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login', response['Location'])

    @patch('payments.views._get_mp_sdk')
    def test_init_creates_preference_and_shows_redirect(self, mock_get_sdk):
        """Con SDK ok, init crea preferencia y renderiza mercadopago_redirect.html."""
        mock_sdk = MagicMock()
        mock_sdk.preference.return_value.create.return_value = make_mp_preference_response()
        mock_get_sdk.return_value = mock_sdk

        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        url = reverse('mercadopago_init')
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'payments/mercadopago_redirect.html')
        self.assertIn('init_point', response.context)
        self.assertIn('mercadopago', response.context['init_point'])
        preference_data = mock_sdk.preference.return_value.create.call_args[0][0]
        self.assertTrue(preference_data['expires'])
        self.assertIn('expiration_date_to', preference_data)
        self.assertNotIn('identification', preference_data['payer'])
        pending = PendingMPPayment.objects.get(preference_id='TEST-PREF-123')
        self.assertGreater(pending.reservation_expires_at, timezone.now())

    @patch('payments.views._get_mp_sdk')
    def test_init_sdk_exception_redirects_to_event(self, mock_get_sdk):
        """Si el SDK lanza excepción, redirige al detalle del evento con error."""
        mock_sdk = MagicMock()
        mock_sdk.preference.return_value.create.side_effect = Exception("Connection error")
        mock_get_sdk.return_value = mock_sdk

        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        url = reverse('mercadopago_init')
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        storage = list(response.wsgi_request._messages)
        self.assertTrue(any('Error' in str(m) for m in storage))

    @patch('payments.views._get_mp_sdk')
    def test_init_bad_status_redirects_to_event(self, mock_get_sdk):
        """Si MP retorna status != 200/201, redirige al evento con error."""
        mock_sdk = MagicMock()
        mock_sdk.preference.return_value.create.return_value = make_mp_preference_response(status=400)
        mock_get_sdk.return_value = mock_sdk

        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        url = reverse('mercadopago_init')
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'],
            reverse('event_detail', kwargs={'pk': self.event.id}),
        )
        self.assertEqual(PendingMPPayment.objects.count(), 0)

    def test_init_no_stock_redirects(self):
        """Si no hay stock, redirige al evento con mensaje de error."""
        self.ticket_type.quantity_available = 0
        self.ticket_type.save()

        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        url = reverse('mercadopago_init')
        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        storage = list(response.wsgi_request._messages)
        self.assertTrue(any('agotado' in str(m).lower() for m in storage))

    @patch('payments.views._get_mp_sdk')
    def test_active_pending_checkout_reserves_inventory(self, mock_get_sdk):
        mock_sdk = MagicMock()
        mock_sdk.preference.return_value.create.side_effect = [
            make_mp_preference_response('RESERVATION-1'),
            make_mp_preference_response('RESERVATION-2'),
        ]
        mock_get_sdk.return_value = mock_sdk
        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 7}
        session.save()

        first_response = self.client.get(reverse('mercadopago_init'))
        self.assertEqual(first_response.status_code, 200)

        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 4}
        session.save()
        second_response = self.client.get(reverse('mercadopago_init'))

        self.assertEqual(second_response.status_code, 302)
        self.assertEqual(
            second_response['Location'],
            reverse('event_detail', kwargs={'pk': self.event.id}),
        )
        self.assertEqual(PendingMPPayment.objects.count(), 1)

    @patch('payments.views._get_mp_sdk')
    def test_expired_reservation_releases_inventory(self, mock_get_sdk):
        mock_sdk = MagicMock()
        mock_sdk.preference.return_value.create.return_value = make_mp_preference_response()
        mock_get_sdk.return_value = mock_sdk
        PendingMPPayment.objects.create(
            preference_id='EXPIRED-PREFERENCE',
            user=self.user,
            cart_data={str(self.ticket_type.id): 10},
            external_reference='expired-order',
            amount=self.ticket_type.price * 10,
            reservation_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.client.login(username='mpinit', password='testpass123')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 10}
        session.save()

        response = self.client.get(reverse('mercadopago_init'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(PendingMPPayment.objects.count(), 2)


# ---------------------------------------------------------------------------
# Tests: mercadopago_success
# ---------------------------------------------------------------------------

class MercadoPagoSuccessViewTests(TestCase):
    """Tests para el callback mercadopago_success."""

    def setUp(self):
        self.client = Client()
        (self.user, self.venue, self.category,
         self.event, self.ticket_type) = create_test_fixtures('mpsuccess', 'mpsuccess@example.com')
        self.preference_id = 'TEST-PREF-SUCCESS-001'

    def _create_pending(self):
        """Crea un PendingMPPayment y lo guarda en la sesión del cliente."""
        from payments.models import PendingMPPayment
        pending = PendingMPPayment.objects.create(
            preference_id=self.preference_id,
            user=self.user,
            cart_data={str(self.ticket_type.id): 1},
            external_reference=f"evt-{self.ticket_type.event.id}-{self.user.id}",
            amount=self.ticket_type.price,
        )
        self.client.login(username='mpsuccess', password='testpass123')
        session = self.client.session
        session['checkout_event_id'] = self.ticket_type.event.id
        session['mp_preference_id'] = self.preference_id
        session.save()
        return pending

    @patch('payments.views._get_mp_sdk')
    def test_success_approved_creates_ticket_only_after_api_confirmation(self, mock_get_sdk):
        """Status approved → crea un ticket y descuenta stock."""
        pending = self._create_pending()
        initial_stock = self.ticket_type.quantity_available
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(pending)
        mock_get_sdk.return_value = mock_sdk

        url = reverse('mercadopago_success')
        response = self.client.get(url, {
            'payment_id': 'PAY-001',
            'status': 'approved',
            'preference_id': self.preference_id,
            'external_reference': f"evt-{self.ticket_type.event.id}-{self.user.id}",
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 1)

        self.ticket_type.refresh_from_db()
        self.assertEqual(self.ticket_type.quantity_available, initial_stock - 1)

    @patch('payments.views._get_mp_sdk')
    def test_success_query_approval_does_not_issue_ticket_without_approved_payment(self, mock_get_sdk):
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            status='rejected',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self.client.get(reverse('mercadopago_success'), {
            'payment_id': 'PAY-FORGED',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    @patch('payments.views._get_mp_sdk')
    def test_success_accepts_verified_payment_with_preference_alias(self, mock_get_sdk):
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            payment_id='PAY-PREFERENCE-ALIAS',
            preference_id='provider-preference-alias',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self.client.get(reverse('mercadopago_success'), {
            'payment_id': 'PAY-PREFERENCE-ALIAS',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 1)

    @patch('payments.views._get_mp_sdk')
    def test_approved_payment_with_unmatched_reference_stays_pending(self, mock_get_sdk):
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            payment_id='PAY-WRONG-REFERENCE',
            external_reference='another-order',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self.client.get(reverse('mercadopago_success'), {
            'payment_id': 'PAY-WRONG-REFERENCE',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn('pending', response['Location'])
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    @patch('payments.views._get_mp_sdk')
    def test_verify_issues_ticket_only_for_matching_approved_payment(self, mock_get_sdk):
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.search.return_value = {
            'status': 200,
            'response': {
                'results': [{
                    'id': 'PAY-POLL-001',
                    'status': 'approved',
                    'preference_id': pending.preference_id,
                    'external_reference': pending.external_reference,
                    'transaction_amount': str(pending.amount),
                    'currency_id': 'CLP',
                }]
            },
        }
        mock_get_sdk.return_value = mock_sdk

        response = self.client.get(reverse('mercadopago_verify'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'approved')
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 1)
        mock_sdk.payment.return_value.search.assert_called_once_with({
            'external_reference': pending.external_reference,
            'sort': 'date_created',
            'criteria': 'desc',
        })

    def test_callback_cannot_access_another_users_pending_preference(self):
        self._create_pending()
        other_user = User.objects.create_user(
            username='other-mp-user',
            email='other-mp-user@example.com',
            password='testpass123',
        )
        self.client.logout()
        self.client.login(username=other_user.username, password='testpass123')

        response = self.client.get(reverse('mercadopago_success'), {
            'payment_id': 'PAY-OTHER',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    @patch('payments.views._get_mp_sdk')
    def test_payment_amount_mismatch_does_not_issue_ticket(self, mock_get_sdk):
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            transaction_amount='1',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self.client.get(reverse('mercadopago_success'), {
            'payment_id': 'PAY-WRONG-AMOUNT',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    def test_success_pending_redirects_to_pending_page(self):
        """Status pending → redirige a mercadopago_pending."""
        self._create_pending()

        url = reverse('mercadopago_success')
        response = self.client.get(url, {
            'payment_id': 'PAY-002',
            'status': 'pending',
            'external_reference': f"evt-{self.ticket_type.event.id}-{self.user.id}",
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn('pending', response['Location'])
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    def test_success_rejected_redirects_to_failure_page(self):
        """Status rejected → redirige a mercadopago_failure."""
        self._create_pending()

        url = reverse('mercadopago_success')
        response = self.client.get(url, {
            'payment_id': 'PAY-003',
            'status': 'rejected',
            'external_reference': f"evt-{self.ticket_type.event.id}-{self.user.id}",
        })

        self.assertEqual(response.status_code, 302)
        self.assertIn('failure', response['Location'])
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 0)

    @patch('payments.views._get_mp_sdk')
    def test_success_approved_uses_preference_id_param(self, mock_get_sdk):
        """Cuando MP envía preference_id en la URL, se usa para encontrar el PendingMPPayment."""
        pending = self._create_pending()
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            payment_id='PAY-004',
        )
        mock_get_sdk.return_value = mock_sdk

        url = reverse('mercadopago_success')
        response = self.client.get(url, {
            'payment_id': 'PAY-004',
            'status': 'approved',
            'preference_id': self.preference_id,
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 1)

    def test_success_requires_login(self):
        """Usuario no autenticado es redirigido al login."""
        url = reverse('mercadopago_success')
        response = self.client.get(url, {'status': 'approved'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login', response['Location'])


# ---------------------------------------------------------------------------
# Tests: páginas de resultado (failure, pending)
# ---------------------------------------------------------------------------

class MercadoPagoResultPagesTests(TestCase):
    """Tests para las páginas de resultado (failure, pending)."""

    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_user(
            username='resultuser',
            email='result@example.com',
            password='testpass123',
        )
        self.client.login(username='resultuser', password='testpass123')

    def test_failure_page_renders(self):
        """La página de fallo renderiza correctamente."""
        url = reverse('mercadopago_failure')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'payments/mercadopago_failure.html')

    def test_pending_page_renders(self):
        """La página de pago pendiente renderiza correctamente."""
        url = reverse('mercadopago_pending')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'payments/mercadopago_pending.html')

    def test_failure_requires_login(self):
        self.client.logout()
        url = reverse('mercadopago_failure')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login', response['Location'])

    def test_pending_requires_login(self):
        self.client.logout()
        url = reverse('mercadopago_pending')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login', response['Location'])


class MercadoPagoPendingBannerTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.user, _, _, self.event, self.ticket_type = create_test_fixtures('mpbanner')
        self.client.login(username='mpbanner', password='testpass123')

    def _create_pending(self, expires_at):
        return PendingMPPayment.objects.create(
            preference_id='BANNER-PREFERENCE',
            user=self.user,
            cart_data={str(self.ticket_type.id): 2},
            external_reference='banner-order',
            amount=self.ticket_type.price * 2,
            reservation_expires_at=expires_at,
        )

    def test_active_pending_payment_shows_cart_from_saved_data(self):
        self._create_pending(timezone.now() + timedelta(minutes=5))

        response = self.client.get(reverse('my_tickets'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.event.title)
        self.assertContains(response, f'{self.ticket_type.name} × 2')

    def test_expired_pending_payment_is_not_shown(self):
        self._create_pending(timezone.now() - timedelta(seconds=1))

        response = self.client.get(reverse('my_tickets'))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'mp-recovery-banner')

    @patch('payments.views._get_mp_sdk')
    def test_banner_recovery_flow_creates_ticket_and_returns_to_ticket_page(self, mock_get_sdk):
        pending = self._create_pending(timezone.now() + timedelta(minutes=5))
        initial_stock = self.ticket_type.quantity_available
        page_response = self.client.get(reverse('my_tickets'))

        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.search.return_value = {
            'status': 200,
            'response': {
                'results': [{
                    'id': 'PAY-BANNER-001',
                    'status': 'approved',
                    'preference_id': pending.preference_id,
                    'external_reference': pending.external_reference,
                    'transaction_amount': str(pending.amount),
                    'currency_id': 'CLP',
                }]
            },
        }
        mock_get_sdk.return_value = mock_sdk

        recovery_response = self.client.get(reverse('mercadopago_verify'))

        self.assertEqual(page_response.status_code, 200)
        self.assertContains(page_response, 'mp-recovery-banner')
        self.assertEqual(recovery_response.status_code, 200)
        self.assertEqual(recovery_response.json()['status'], 'approved')
        ticket_page = self.client.get(recovery_response.json()['redirect'])
        self.assertEqual(ticket_page.status_code, 200)
        self.assertEqual(Ticket.objects.filter(buyer=self.user).count(), 2)
        pending.refresh_from_db()
        self.assertTrue(pending.processed)
        self.ticket_type.refresh_from_db()
        self.assertEqual(self.ticket_type.quantity_available, initial_stock - 2)


# ---------------------------------------------------------------------------
# Tests: Webhook IPN
# ---------------------------------------------------------------------------

class MercadoPagoWebhookTests(TestCase):
    """Tests para el endpoint de Webhook/IPN."""

    def setUp(self):
        self.client = Client()

    def _post_signed_webhook(self, payload, resource_id, signature=None, request_id=None):
        if signature is None:
            signature, request_id = webhook_signature(resource_id)
        return self.client.post(
            reverse('mercadopago_webhook'),
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_SIGNATURE=signature,
            HTTP_X_REQUEST_ID=request_id,
        )

    def test_webhook_get_returns_405(self):
        """El webhook sólo acepta POST."""
        url = reverse('mercadopago_webhook')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 405)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    @patch('payments.views._get_mp_sdk')
    def test_webhook_post_payment_notification_returns_200(self, mock_get_sdk):
        """Notificación firmada y pago confirmado crea los boletos."""
        user, _, _, _, ticket_type = create_test_fixtures('mpwebhook')
        pending = PendingMPPayment.objects.create(
            preference_id='TEST-WEBHOOK-PREFERENCE',
            user=user,
            cart_data={str(ticket_type.id): 1},
            external_reference='webhook-order',
            amount=ticket_type.price,
            reservation_expires_at=timezone.now() + timedelta(minutes=15),
        )
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            payment_id='12345678',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '12345678'}},
            '12345678',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Ticket.objects.filter(buyer=user).count(), 1)
        pending.refresh_from_db()
        self.assertTrue(pending.processed)
        duplicate_response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '12345678'}},
            '12345678',
        )
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertEqual(Ticket.objects.filter(buyer=user).count(), 1)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    @patch('payments.views._get_mp_sdk')
    def test_merchant_order_webhook_finds_and_processes_approved_payment(self, mock_get_sdk):
        user, _, _, _, ticket_type = create_test_fixtures('mpmerchantorder')
        pending = PendingMPPayment.objects.create(
            preference_id='TEST-MERCHANT-ORDER-PREFERENCE',
            user=user,
            cart_data={str(ticket_type.id): 1},
            external_reference='merchant-order-external-reference',
            amount=ticket_type.price,
            reservation_expires_at=timezone.now() + timedelta(minutes=15),
        )
        mock_sdk = MagicMock()
        mock_sdk.merchant_order.return_value.get.return_value = {
            'status': 200,
            'response': {'payments': [{'id': 'PAY-MERCHANT-ORDER-001'}]},
        }
        mock_sdk.payment.return_value.get.return_value = make_mp_payment_response(
            pending,
            payment_id='PAY-MERCHANT-ORDER-001',
            preference_id='provider-preference-alias',
        )
        mock_get_sdk.return_value = mock_sdk

        response = self._post_signed_webhook(
            {
                'type': 'topic_merchant_order_wh',
                'data': {'id': 'MERCHANT-ORDER-001'},
            },
            'MERCHANT-ORDER-001',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Ticket.objects.filter(buyer=user).count(), 1)
        pending.refresh_from_db()
        self.assertTrue(pending.processed)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    def test_webhook_rejects_invalid_signature(self):
        response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '12345678'}},
            '12345678',
            signature='ts=1700000000,v1=invalid',
            request_id='request-123',
        )
        self.assertEqual(response.status_code, 401)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='')
    def test_webhook_fails_when_secret_is_not_configured(self):
        response = self.client.post(
            reverse('mercadopago_webhook'),
            data='{"type":"payment","data":{"id":"123"}}',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 503)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    def test_webhook_rejects_empty_notification(self):
        response = self.client.post(
            reverse('mercadopago_webhook'),
            data='{}',
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    @patch('payments.views._get_mp_sdk')
    def test_webhook_acknowledges_unknown_payment_used_by_simulator(self, mock_get_sdk):
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = {
            'status': 404,
            'response': {'message': 'Payment not found'},
        }
        mock_get_sdk.return_value = mock_sdk

        response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '123456'}},
            '123456',
        )

        self.assertEqual(response.status_code, 200)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    @patch('payments.views._get_mp_sdk')
    def test_webhook_returns_retryable_error_when_mp_lookup_fails(self, mock_get_sdk):
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.side_effect = RuntimeError('MP unavailable')
        mock_get_sdk.return_value = mock_sdk

        response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '12345678'}},
            '12345678',
        )

        self.assertEqual(response.status_code, 500)

    @override_settings(MERCADOPAGO_WEBHOOK_SECRET='webhook-test-secret')
    @patch('payments.views._get_mp_sdk')
    def test_webhook_accessible_without_session(self, mock_get_sdk):
        """Webhook autenticado por firma, no por una sesión de usuario."""
        mock_sdk = MagicMock()
        mock_sdk.payment.return_value.get.return_value = {
            'status': 200,
            'response': {'id': '999999', 'status': 'rejected'},
        }
        mock_get_sdk.return_value = mock_sdk
        response = self._post_signed_webhook(
            {'type': 'payment', 'data': {'id': '999999'}},
            '999999',
        )
        self.assertEqual(response.status_code, 200)


# ---------------------------------------------------------------------------
# Tests: Integración routing buy_ticket → MP / Webpay / Crypto
# ---------------------------------------------------------------------------

class BuyTicketMPRoutingTests(TestCase):
    """
    Tests de integración: verifica que la selección de 'mp' en el formulario
    de compra redirige correctamente a mercadopago_init,
    y que Webpay y Crypto siguen funcionando sin cambios.
    """

    def setUp(self):
        self.client = Client()
        (self.user, self.venue, self.category,
         self.event, self.ticket_type) = create_test_fixtures('buyroute', 'buyroute@example.com')
        self.client.login(username='buyroute', password='testpass123')

    def test_post_mp_redirects_to_mercadopago_init(self):
        """payment_method='mp' → redirige a mercadopago_init."""
        url = reverse('process_payment')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        response = self.client.post(url, {'payment_method': 'mp'})
        expected = reverse('mercadopago_init')
        self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_post_webpay_still_works(self):
        """Webpay sigue funcionando sin cambios."""
        url = reverse('process_payment')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        response = self.client.post(url, {'payment_method': 'webpay'})
        expected = reverse('webpay_init')
        self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_post_crypto_still_works(self):
        """Crypto sigue funcionando sin cambios."""
        url = reverse('process_payment')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        response = self.client.post(url, {'payment_method': 'crypto'})
        expected = reverse('crypto_init')
        self.assertRedirects(response, expected, fetch_redirect_response=False)

    def test_post_unknown_method_shows_error(self):
        """Método desconocido → mensaje de error y redirige de vuelta."""
        url = reverse('process_payment')
        session = self.client.session
        session['cart'] = {str(self.ticket_type.id): 1}
        session.save()
        response = self.client.post(url, {'payment_method': 'unknown'})
        self.assertEqual(response.status_code, 302)
        storage = list(response.wsgi_request._messages)
        self.assertTrue(any('método' in str(m).lower() or 'seleccione' in str(m).lower()
                            for m in storage))
