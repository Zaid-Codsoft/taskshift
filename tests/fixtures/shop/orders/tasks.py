from decimal import Decimal

from celery import shared_task

from shop.celery import app

from .models import Invoice, Order


@shared_task
def send_receipt(order_id):
    return None


@shared_task(queue="emails", ignore_result=True)
def send_welcome(user_id, name="friend"):
    pass


@app.task(bind=True)
def export_orders(self, report_id):
    print(self.request.id, self.request.retries)


@shared_task(bind=True, autoretry_for=(ConnectionError,), max_retries=3)
def sync_payment(self, order_id):
    if order_id is None:
        raise self.retry(countdown=5)


@shared_task(rate_limit="10/m")
def call_api(item_id):
    pass


@shared_task
def charge(order_id, amount: Decimal):
    pass


@shared_task
def create_invoice(order_id):
    return Invoice.objects.create(order_id=order_id)


@shared_task
def nightly_report():
    pass


@shared_task
def fetch(url):
    return url


@shared_task
def parse(body):
    return body
