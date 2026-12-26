import os

from flask import current_app
from db.extensions import db
from models.order import Order
from models.collaborator import Collaborator
from models.vendor import Vendor
from models.orderItem import OrderItem
from models.product import Product
from models.communication import Communication
from datetime import datetime
from services.hash_mail import money, render as render_email, send_template

class NotificationService:
    
    @staticmethod
    def send_order_notification_email(order_id):
        """Send order notification email to collaborator with clean professional HTML."""
        try:
            order = Order.query.get(order_id)
            if not order:
                current_app.logger.error(f"Order {order_id} not found")
                return False

            collaborator = Collaborator.query.get(order.collaborator_id)
            vendor = Vendor.query.get(order.cafe_id)
            items = OrderItem.query.filter_by(order_id=order_id).all()
            
            # Get vendor contact info (filtered by primaryjoin)
            vendor_email = getattr(vendor.contact_info, 'email', 'N/A') if vendor and vendor.contact_info else 'N/A'
            vendor_phone = getattr(vendor.contact_info, 'phone', 'N/A') if vendor and vendor.contact_info else 'N/A'

            products = []
            for item in items:
                p = Product.query.get(item.product_id)
                products.append({
                    "name": str(p.name) if p else f"Product #{item.product_id}",
                    "quantity": str(item.quantity),
                    "unit_price": money(item.unit_price),
                    "subtotal": money(item.subtotal),
                })
            net_payable = float(order.total_amount) - float(order.commission_amount)
            context = {
                "collaborator_name": collaborator.name,
                "order_id": order.order_id,
                "order_date": order.order_date.strftime('%d %b %Y, %H:%M') if order.order_date else "",
                "order_status": str(order.status or "").capitalize(),
                "cafe_name": vendor.public_name if vendor else "",
                "cafe_owner": vendor.owner_name if vendor else "",
                "cafe_email": vendor_email,
                "cafe_phone": vendor_phone,
                "total_amount": money(order.total_amount),
                "commission_amount": money(order.commission_amount),
                "net_payable": money(net_payable),
                "min_order_quantity": collaborator.min_order_quantity,
                "item_count": len(products),
                "items": products,
            }
            rendered = render_email("marketplace.order_received", context)
            subject, text_body = rendered.subject, rendered.text
            cc = [e.strip() for e in (os.getenv("ORDER_NOTIFICATION_CC") or "bhanu.joshi@hashforgamers.com,Zeyan.ansari@hashforgamers.com").split(",") if e.strip()]
            status = 'sent' if send_template("marketplace.order_received", [collaborator.email], context, cc=cc) else 'failed'

            db.session.add(Communication(
                collaborator_id=collaborator.collaborator_id,
                subject=subject,
                body=text_body,
                sent_at=datetime.utcnow(),
                status=status
            ))
            db.session.commit()

            return True

        except Exception as e:
            current_app.logger.error(f"Failed to send order notification: {e}")
            db.session.rollback()
            return False

    @staticmethod
    def send_invoice_notification_email(collaborator_email, collaborator_name, invoice_data):
        """Send invoice notification email with table format"""
        try:
            return send_template("marketplace.commission_invoice", [collaborator_email], {
                "collaborator_name": collaborator_name,
                "invoice_id": invoice_data.get('invoice_id'),
                "total_commission": money(invoice_data.get('total_commission', 0)),
                "due_date": str(invoice_data.get('due_date') or ""),
                "dashboard_url": (os.getenv("HASH_DASHBOARD_URL") or "https://dashboard.hashforgamers.com"),
            })
        except Exception as e:
            current_app.logger.error(f"Failed to send invoice notification: {e}")
            return False
