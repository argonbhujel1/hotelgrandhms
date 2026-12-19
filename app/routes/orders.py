from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from app import db
from app.models.order import Order
from app.services.order_service import change_order_status, create_order
from app.models.menu import MenuItem, MenuCategory
from app.models.room import Room, RestaurantTable
from app.models.booking import Booking
from decimal import Decimal
from app.utils.decorators import permission_required
from app.utils.audit import log_activity
from datetime import date
from sqlalchemy import func

orders_bp = Blueprint("orders", __name__)


@orders_bp.route("/")
@login_required
@permission_required("orders.view")
def list_orders():
    status = request.args.get("status", "")
    source = request.args.get("source", "")
    q = Order.query
    if status:
        q = q.filter_by(status=status)
    if source:
        q = q.filter_by(source=source)
    orders = q.order_by(Order.created_at.desc()).limit(150).all()

    today = date.today()
    cards = {
        "total": Order.query.filter(func.date(Order.created_at) == today).count(),
        "new": Order.query.filter_by(status="NEW").count(),
        "preparing": Order.query.filter(Order.status.in_(["ACCEPTED", "PREPARING"])).count(),
        "ready": Order.query.filter_by(status="READY").count(),
        "delivered": Order.query.filter_by(status="DELIVERED").count(),
        "completed": Order.query.filter_by(status="COMPLETED").count(),
        "cancelled": Order.query.filter_by(status="CANCELLED").count(),
    }
    return render_template("orders/list.html", orders=orders, cards=cards, status=status, source=source)


@orders_bp.route("/<int:oid>")
@login_required
@permission_required("orders.details")
def detail(oid):
    order = db.session.get(Order, oid)
    if not order:
        flash("Order not found.", "danger")
        return redirect(url_for("orders.list_orders"))
    return render_template("orders/detail.html", order=order)


@orders_bp.route("/<int:oid>/status", methods=["POST"])
@login_required
@permission_required("orders.status")
def set_status(oid):
    order = db.session.get(Order, oid)
    if not order:
        flash("Not found.", "danger")
        return redirect(url_for("orders.list_orders"))
    new_status = request.form.get("status")
    try:
        change_order_status(order, new_status, user_id=current_user.id)
        log_activity("order_status", module="orders", record_id=order.id, details=new_status)
        flash(f"Order {order.order_number} → {new_status}", "success")
    except ValueError as e:
        flash(str(e), "danger")
    return redirect(request.referrer or url_for("orders.list_orders"))

def _booking_for_room(room):
    """Find the current/next active guest booking for an HMS room."""
    active_statuses = ("checked_in", "confirmed", "booked", "reserved", "pending")
    candidates = Booking.query.filter(
        func.lower(Booking.status).in_(active_statuses),
        ((Booking.room_id == room.id) | (func.lower(func.trim(Booking.room_number)) == str(room.number).strip().lower()))
    ).order_by(Booking.check_in.desc(), Booking.id.desc()).all()
    if not candidates:
        return None
    # Prefer an actual checked-in guest, then a confirmed/booked reservation.
    priority = {"checked_in": 0, "confirmed": 1, "booked": 2, "reserved": 3, "pending": 4}
    return min(candidates, key=lambda b: (priority.get((b.status or "").lower(), 9), -(b.id or 0)))


@orders_bp.route("/room-customer/<int:room_id>")
@login_required
@permission_required("orders.accept")
def room_customer(room_id):
    room = db.session.get(Room, room_id)
    if not room:
        return jsonify({"ok": False, "found": False, "message": "Room not found"}), 404
    booking = _booking_for_room(room)
    if not booking:
        return jsonify({"ok": True, "found": False})
    return jsonify({
        "ok": True,
        "found": True,
        "name": booking.guest_name or "",
        "email": booking.email or booking.guest_email or "",
        "phone": booking.phone or booking.guest_phone or "",
        "booking_status": booking.status or "",
    })


@orders_bp.route("/manual", methods=["GET", "POST"])
@login_required
@permission_required("orders.accept")
def manual_add():
    """Manual order entry — customer email is optional; order goes onto an open folio."""
    categories = MenuCategory.query.filter_by(is_active=True).order_by(MenuCategory.sort_order).all()
    items = MenuItem.query.filter_by(is_active=True, is_available=True).all()
    rooms = Room.query.filter_by(is_active=True).order_by(Room.number).all()
    tables = RestaurantTable.query.filter_by(is_active=True).order_by(RestaurantTable.number).all()
    if request.method == "POST":
        source = (request.form.get("source") or "COUNTER").upper()
        if source not in ("COUNTER", "ROOM", "TABLE"):
            source = "COUNTER"
        room_id = request.form.get("room_id") or None
        table_id = request.form.get("table_id") or None
        room_id = int(room_id) if source == "ROOM" and room_id else None
        table_id = int(table_id) if source == "TABLE" and table_id else None
        if source == "ROOM" and not room_id:
            flash("Please select a room.", "danger")
            return render_template("orders/manual.html", categories=categories, items=items, rooms=rooms, tables=tables)
        if source == "TABLE" and not table_id:
            flash("Please select a table.", "danger")
            return render_template("orders/manual.html", categories=categories, items=items, rooms=rooms, tables=tables)
        customer_name = (request.form.get("customer_name") or "").strip()
        email = (request.form.get("customer_email") or "").strip()
        active_booking = None
        if source == "ROOM" and room_id:
            selected_room = db.session.get(Room, room_id)
            active_booking = _booking_for_room(selected_room) if selected_room else None
            if active_booking:
                customer_name = active_booking.guest_name or customer_name
                email = active_booking.email or active_booking.guest_email or email
        if email and "@" not in email:
            flash("Please enter a valid customer email or leave it blank.", "danger")
            return render_template("orders/manual.html", categories=categories, items=items, rooms=rooms, tables=tables)
        item_ids = request.form.getlist("item_id")
        qtys = request.form.getlist("qty")
        items_data = []
        for iid, qty in zip(item_ids, qtys):
            if int(qty) > 0:
                items_data.append({"menu_item_id": int(iid), "quantity": int(qty)})
        if not items_data:
            flash("Select at least one item.", "danger")
            return render_template("orders/manual.html", categories=categories, items=items, rooms=rooms, tables=tables)
        try:
            from app.services.folio_service import get_or_open_folio
            folio = get_or_open_folio(
                source=source,
                room_id=room_id,
                table_id=table_id,
                customer_name=customer_name,
                user_id=current_user.id,
                booking_id=active_booking.id if active_booking else None,
                check_in_date=(active_booking.check_in.date() if active_booking and active_booking.check_in and hasattr(active_booking.check_in, "date") else (active_booking.check_in if active_booking else None)),
                check_out_date=(active_booking.check_out.date() if active_booking and active_booking.check_out and hasattr(active_booking.check_out, "date") else (active_booking.check_out if active_booking else None)),
            )
            if active_booking and source == "ROOM":
                # Keep manually-added room orders attached to the guest's existing stay folio.
                if not getattr(folio, "booking_id", None):
                    folio.booking_id = active_booking.id
                if not getattr(folio, "check_in_date", None) and active_booking.check_in:
                    folio.check_in_date = active_booking.check_in.date() if hasattr(active_booking.check_in, "date") else active_booking.check_in
                if not getattr(folio, "room_rate", None):
                    selected_room = db.session.get(Room, room_id)
                    if selected_room:
                        folio.room_rate = selected_room.price or 0
                db.session.flush()
            order = create_order(
                source=source,
                items_data=items_data,
                room_id=room_id,
                table_id=table_id,
                customer_name=customer_name,
                customer_email=email or None,
                special_instructions=request.form.get("notes"),
                created_by_id=current_user.id,
                folio_id=folio.id,
            )
            log_activity("manual_order", module="orders", record_id=order.id)
            # Push + email hooks
            try:
                from app.services.push_service import notify_roles
                notify_roles(
                    ["kitchen", "admin", "staff", "super_admin"],
                    title="🔔 New Order",
                    body=f"{order.order_number} · Rs. {order.total}",
                    url=f"/orders/{order.id}",
                    tag="order-new",
                )
            except Exception:
                pass
            flash(f"Order {order.order_number} created and added to billing folio.", "success")
            return redirect(url_for("billing.list_bills") if source == "COUNTER" else url_for("orders.detail", oid=order.id))
        except ValueError as e:
            flash(str(e), "danger")
        except Exception as e:
            flash(f"Order failed: {e}", "danger")
    return render_template("orders/manual.html", categories=categories, items=items, rooms=rooms, tables=tables)
