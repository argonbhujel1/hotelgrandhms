from flask import Blueprint, render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user
from app import db
from app.models.billing import Bill
from app.models.order import Order
from app.models.folio import Folio
from app.services.billing_service import create_bill_from_order
from app.services.folio_service import close_folio_and_bill, ensure_room_nights
from app.utils.decorators import permission_required
from app.utils.audit import log_activity
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

billing_bp = Blueprint("billing", __name__)


@billing_bp.route("/")
@login_required
@permission_required("billing.view")
def list_bills():
    # Auto-open room folios for active bookings missing one
    try:
        from app.models.booking import Booking
        from app.services.folio_service import get_or_open_folio
        from app.models.room import Room
        active = Booking.query.filter(
            Booking.status.in_(["confirmed", "checked_in", "booked", "pending"])
        ).all()
        for b in active:
            if not b.room_id:
                continue
            existing = Folio.query.filter_by(status="open", source="ROOM", room_id=b.room_id).first()
            if existing:
                if not existing.booking_id:
                    existing.booking_id = b.id
                    db.session.commit()
                continue
            room = db.session.get(Room, b.room_id)
            folio = get_or_open_folio(
                "ROOM",
                room_id=b.room_id,
                customer_name=getattr(b, "guest_name", None) or "Guest",
                user_id=current_user.id,
                room_rate=(room.price if room else 0) or 0,
                booking_id=b.id,
                check_in_date=(b.check_in.date() if b.check_in and hasattr(b.check_in, "date") else b.check_in),
                check_out_date=(b.check_out.date() if b.check_out and hasattr(b.check_out, "date") else b.check_out),
            )
            try:
                ci = getattr(b, "check_in", None)
                if ci and hasattr(folio, "check_in_date"):
                    folio.check_in_date = ci.date() if hasattr(ci, "date") else ci
            except Exception:
                pass
        db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass

    bills = Bill.query.order_by(Bill.created_at.desc()).limit(100).all()
    # Pending: delivered orders without bill, and open folios
    pending_orders = (
        Order.query.filter(
            Order.status.in_(["DELIVERED", "READY", "COMPLETED"]),
            Order.bill == None,  # noqa: E711
        )
        .order_by(Order.created_at.desc())
        .limit(50)
        .all()
    )
    # Filter those not already on closed folio bill
    pending_orders = [o for o in pending_orders if not (o.folio and o.folio.status == "closed")]
    open_folios = Folio.query.filter_by(status="open").order_by(Folio.opened_at.desc()).all()
    for f in open_folios:
        if f.source == "ROOM":
            ensure_room_nights(f, current_user.id)
    open_folios = Folio.query.filter_by(status="open").order_by(Folio.opened_at.desc()).all()
    return render_template(
        "billing/list.html",
        bills=bills,
        pending_orders=pending_orders,
        open_folios=open_folios,
    )


@billing_bp.route("/<int:bill_id>")
@login_required
@permission_required("billing.view")
def view_bill(bill_id):
    bill = db.session.get(Bill, bill_id)
    if not bill:
        flash("Bill not found.", "danger")
        return redirect(url_for("billing.list_bills"))
    return render_template("billing/view.html", bill=bill, reprint=False)


def _build_bill_pdf(bill):
    """Create a compact A4 PDF copy of the bill for the guest email."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as PDFImage
    from flask import current_app
    import os
    from urllib.request import urlopen

    from app.models.settings import BusinessSettings
    hotel_settings = BusinessSettings.query.first()
    pan_number = bill.pan or (hotel_settings.pan if hotel_settings else "") or "—"
    vat_number = bill.vat_number or (hotel_settings.vat_number if hotel_settings else "") or "—"
    def branding_image(path, max_width, max_height):
        """Load a configured local-static or remote branding image for the emailed PDF."""
        if not path:
            return None
        try:
            if str(path).startswith(("https://", "http://")):
                with urlopen(str(path), timeout=6) as response:
                    image_data = BytesIO(response.read())
            else:
                relative = str(path).lstrip("/")
                if relative.startswith("static/"):
                    relative = relative[len("static/"):]
                image_path = os.path.join(current_app.static_folder, relative)
                if not os.path.isfile(image_path):
                    return None
                image_data = image_path
            return PDFImage(image_data, width=max_width, height=max_height, kind="proportional", hAlign="CENTER")
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Could not load bill branding image: %s", path)
            return None

    header_logo = branding_image(hotel_settings.logo_path if hotel_settings else None, 42*mm, 20*mm)
    authorized_favicon = branding_image(hotel_settings.favicon_path if hotel_settings else None, 15*mm, 15*mm)
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, rightMargin=14*mm, leftMargin=14*mm,
                            topMargin=14*mm, bottomMargin=14*mm)
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="HotelTitle", parent=styles["Title"], alignment=TA_CENTER, fontSize=18, leading=22))
    styles.add(ParagraphStyle(name="CenterSmall", parent=styles["Normal"], alignment=TA_CENTER, fontSize=9))
    styles.add(ParagraphStyle(name="RightSmall", parent=styles["Normal"], alignment=TA_RIGHT, fontSize=9))
    story = []
    if header_logo:
        story.extend([header_logo, Spacer(1, 2*mm)])
    story.extend([
        Paragraph(escape(bill.hotel_name or "HOTEL GRAND GARDEN"), styles["HotelTitle"]),
        Paragraph(escape(bill.business_name or "Family Restaurant &amp; Bar"), styles["CenterSmall"]),
        Paragraph(escape(bill.address or ""), styles["CenterSmall"]),
        Paragraph(f"PAN No.: {escape(pan_number)} &nbsp; VAT: {escape(vat_number)}", styles["CenterSmall"]),
        Paragraph(escape(bill.phone or ""), styles["CenterSmall"]),
        Spacer(1, 8*mm),
        Paragraph(f"<b>Bill No:</b> {escape(bill.bill_number)}", styles["Normal"]),
        Paragraph(f"<b>Date:</b> {bill.created_at.strftime('%d/%m/%Y %H:%M') if bill.created_at else '—'}", styles["Normal"]),
        Paragraph(f"<b>Customer:</b> {escape(bill.customer_name or 'Guest')}", styles["Normal"]),
        Paragraph(f"<b>Type:</b> {escape(bill.source_label or '—')}", styles["Normal"]),
        Spacer(1, 4*mm),
    ])
    rows = [["Item", "Qty", "Rate (Rs.)", "Amount (Rs.)"]]
    if bill.order:
        for item in bill.order.items:
            rows.append([escape(str(item.item_name)), str(item.quantity), str(item.unit_price), str(item.line_total)])
    if bill.folio:
        for charge in bill.folio.charges:
            rows.append([escape(str(charge.description or "Charge")), "1", str(charge.amount), str(charge.amount)])
        for order in bill.folio.orders:
            if order.status == "CANCELLED" or (bill.order and order.id == bill.order.id):
                continue
            for item in order.items:
                rows.append([escape(str(item.item_name)), str(item.quantity), str(item.unit_price), str(item.line_total)])
    if len(rows) == 1:
        rows.append(["Bill total", "1", str(bill.total), str(bill.total)])
    table = Table(rows, colWidths=[91*mm, 18*mm, 35*mm, 38*mm], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#202020")),
        ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
        ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#bbbbbb")),
        ("ALIGN", (1,1), (-1,-1), "RIGHT"),
        ("FONTSIZE", (0,0), (-1,-1), 9),
        ("PADDING", (0,0), (-1,-1), 6),
    ]))
    story.extend([table, Spacer(1, 6*mm)])
    totals = [
        ["Subtotal (VAT Incl.)", f"Rs. {bill.subtotal}"],
        ["Discount", f"Rs. {bill.discount}"],
        ["Before VAT", f"Rs. {bill.price_before_vat}"],
        [f"VAT Included ({bill.vat_rate}%)", f"Rs. {bill.vat_amount}"],
        ["TOTAL", f"Rs. {bill.total}"],
        ["Payment", str(bill.payment_method or "—")],
        ["Received", f"Rs. {bill.amount_received}"],
        ["Change", f"Rs. {bill.change_amount}"],
    ]
    summary = Table(totals, colWidths=[130*mm, 52*mm], hAlign="RIGHT")
    summary.setStyle(TableStyle([
        ("ALIGN", (1,0), (1,-1), "RIGHT"),
        ("FONTNAME", (0,-4), (-1,-4), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,-1), 9),
        ("LINEABOVE", (0,-4), (-1,-4), .8, colors.black),
        ("PADDING", (0,0), (-1,-1), 5),
    ]))
    story.extend([summary, Spacer(1, 12*mm)])
    if authorized_favicon:
        story.extend([authorized_favicon, Spacer(1, 1*mm)])
    story.extend([
        Paragraph("<b>Authorized Sign</b>", styles["CenterSmall"]),
        Spacer(1, 2*mm),
        Paragraph("Thank you for visiting Hotel Grand Garden.", styles["CenterSmall"])
    ])
    def watermark(canvas, document):
        canvas.saveState()
        canvas.setFillColor(colors.Color(.82, .82, .82, alpha=.35))
        canvas.setFont("Helvetica-Bold", 42)
        canvas.translate(A4[0]/2, A4[1]/2)
        canvas.rotate(32)
        canvas.drawCentredString(0, 0, "HOTEL GRAND")
        canvas.restoreState()
    doc.build(story, onFirstPage=watermark, onLaterPages=watermark)
    return output.getvalue()


@billing_bp.route("/<int:bill_id>/print")
@login_required
@permission_required("billing.print")
def print_bill(bill_id):
    bill = db.session.get(Bill, bill_id)
    if not bill:
        flash("Bill not found.", "danger")
        return redirect(url_for("billing.list_bills"))
    log_activity("bill_print", module="billing", record_id=bill.id)
    # Send the actual A4 PDF receipt to this guest only when a customer email exists.
    try:
        customer_email = None
        customer_name = bill.customer_name or "Guest"
        if bill.order:
            customer_email = getattr(bill.order, "customer_email", None)
            customer_name = customer_name or getattr(bill.order, "customer_name", None) or "Guest"
        if not customer_email and bill.folio:
            booking = getattr(bill.folio, "booking", None)
            if booking:
                customer_email = getattr(booking, "email", None) or getattr(booking, "guest_email", None)
                customer_name = getattr(booking, "guest_name", None) or customer_name
            if not customer_email:
                for folio_order in bill.folio.orders or []:
                    customer_email = getattr(folio_order, "customer_email", None)
                    if customer_email:
                        break
        if not customer_email and bill.order:
            customer_email = getattr(bill.order, "email", None)

        if customer_email and "@" in customer_email:
            from app.services.email_service import send_email
            pdf_buffer = _build_bill_pdf(bill)
            html = (
                f"<p>Dear {escape(customer_name)},</p>"
                f"<p>Thank you for choosing <strong>Hotel Grand Garden</strong>.</p>"
                f"<p>Your bill <strong>{escape(str(bill.bill_number))}</strong> is attached as an A4 PDF.</p>"
                f"<p><strong>Total: Rs. {escape(str(bill.total))}</strong></p>"
            )
            sent = send_email(
                customer_email,
                f"Your Bill {bill.bill_number} | Hotel Grand Garden",
                html,
                f"Your Hotel Grand Garden bill {bill.bill_number}. Total Rs. {bill.total}.",
                attachments=[(f"{bill.bill_number}.pdf", pdf_buffer, "application/pdf")],
            )
            if sent:
                flash(f"Bill emailed to {customer_email}.", "success")
            else:
                flash("Bill print opened, but email could not be sent. Check HMS mail settings/logs.", "warning")
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Could not email bill %s", bill.bill_number)
        flash("Bill print opened, but customer email failed. Check HMS mail settings/logs.", "warning")
    from app.models.settings import BusinessSettings
    hotel_settings = BusinessSettings.get_settings()
    return render_template("billing/print.html", bill=bill, reprint=False, hotel_settings=hotel_settings)


@billing_bp.route("/<int:bill_id>/reprint")
@login_required
@permission_required("billing.reprint")
def reprint_bill(bill_id):
    bill = db.session.get(Bill, bill_id)
    if not bill:
        flash("Bill not found.", "danger")
        return redirect(url_for("billing.list_bills"))
    log_activity("bill_reprint", module="billing", record_id=bill.id)
    from app.models.settings import BusinessSettings
    hotel_settings = BusinessSettings.get_settings()
    return render_template("billing/print.html", bill=bill, reprint=True, hotel_settings=hotel_settings)


@billing_bp.route("/from-order/<int:order_id>", methods=["POST"])
@login_required
@permission_required("billing.create")
def bill_from_order(order_id):
    order = db.session.get(Order, order_id)
    if not order:
        flash("Order not found.", "danger")
        return redirect(url_for("orders.list_orders"))
    if order.folio_id and order.folio and order.folio.status == "open":
        # Close whole folio
        try:
            bill = close_folio_and_bill(
                order.folio,
                payment_method=request.form.get("payment_method") or "cash",
                amount_received=request.form.get("amount_received"),
                user=current_user,
            )
            flash(f"Folio closed · Bill {bill.bill_number}", "success")
            return redirect(url_for("billing.print_bill", bill_id=bill.id))
        except ValueError as e:
            flash(str(e), "danger")
            return redirect(url_for("billing.list_bills"))
    if order.bill:
        flash("Bill already exists.", "info")
        return redirect(url_for("billing.view_bill", bill_id=order.bill.id))
    try:
        bill = create_bill_from_order(
            order,
            payment_method=request.form.get("payment_method") or "cash",
            amount_received=request.form.get("amount_received"),
            user=current_user,
        )
        flash(f"Bill {bill.bill_number} created.", "success")
        return redirect(url_for("billing.print_bill", bill_id=bill.id))
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for("orders.detail", oid=order_id))


@billing_bp.route("/folio/<int:folio_id>")
@login_required
@permission_required("billing.view")
def view_folio(folio_id):
    folio = db.session.get(Folio, folio_id)
    if not folio:
        flash("Folio not found.", "danger")
        return redirect(url_for("billing.list_bills"))
    if folio.status == "open" and folio.source == "ROOM":
        ensure_room_nights(folio, current_user.id)
        folio = db.session.get(Folio, folio_id)
    return render_template("billing/folio.html", folio=folio)


@billing_bp.route("/folio/<int:folio_id>/close", methods=["POST"])
@login_required
@permission_required("billing.create")
def close_folio(folio_id):
    folio = db.session.get(Folio, folio_id)
    if not folio or folio.status != "open":
        flash("Open folio not found.", "danger")
        return redirect(url_for("billing.list_bills"))
    try:
        bill = close_folio_and_bill(
            folio,
            payment_method=request.form.get("payment_method") or "cash",
            amount_received=request.form.get("amount_received"),
            user=current_user,
            discount=Decimal(request.form.get("discount") or "0"),
        )
        flash(f"Bill {bill.bill_number} created.", "success")
        return redirect(url_for("billing.print_bill", bill_id=bill.id))
    except ValueError as e:
        flash(str(e), "danger")
        return redirect(url_for("billing.view_folio", folio_id=folio_id))



def _send_bill_email(bill) -> bool:
    """Email bill to guest (from order/folio customer_email)."""
    if not bill:
        return False
    to_email = None
    try:
        if bill.order and getattr(bill.order, "customer_email", None):
            to_email = bill.order.customer_email
        if not to_email and bill.folio:
            for o in bill.folio.orders or []:
                if getattr(o, "customer_email", None):
                    to_email = o.customer_email
                    break
        if not to_email:
            to_email = getattr(bill, "customer_email", None)
    except Exception:
        pass
    if not to_email:
        return False
    try:
        from app.services.email_service import notify
        class _G:
            email = to_email
            full_name = bill.customer_name or "Guest"
        items_html = ""
        try:
            lines = []
            if bill.order:
                for i in bill.order.items:
                    lines.append(f"<li>{i.item_name} x{i.quantity} — Rs. {i.line_total}</li>")
            if bill.folio:
                for o in bill.folio.orders:
                    if o.status == "CANCELLED":
                        continue
                    if bill.order and o.id == bill.order.id:
                        continue
                    for i in o.items:
                        lines.append(f"<li>{i.item_name} x{i.quantity} — Rs. {i.line_total}</li>")
            if lines:
                items_html = "<ul>" + "".join(lines) + "</ul>"
        except Exception:
            items_html = ""
        notify(
            _G(),
            "bill_receipt",
            bill_number=bill.bill_number,
            total=str(bill.total),
            payment_method=bill.payment_method or "—",
            source=getattr(bill, "source_label", None) or "—",
            items_html=items_html,
        )
        return True
    except Exception:
        return False
