from fastapi import APIRouter, FastAPI, Depends, HTTPException, status, Request, Response, Form, BackgroundTasks, Query
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm 
from app.helpers import validate_container_number, get_schedule, format_vladivostok_time, parse_datetime  
from app.db import engine, Base, get_db, dadatoken
from sqlalchemy import select, delete , update, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, joinedload
from app.models import User, Counterparty, CargoOrder, UserRole, Port, TransportType, Equipment, Container, Company, CargoItem, Voyage, Vessel
from app.auth import verify_password, create_access_token, get_current_user, hash_password, require_staff, require_admin 
from app.schemas import Token, UserLogin, CounterpartyCreate, CounterpartyRead, OrderRead, UserCreate
from fastapi.templating import Jinja2Templates
from typing import List, Optional
from datetime import datetime, date, timedelta
import httpx, html, json
from xhtml2pdf import pisa
from io import BytesIO
from app.config import settings
fit = settings.FIT

router = APIRouter(
    prefix="/containers",
    dependencies=[Depends(require_staff)],
    tags=["containers"]
)
from app.bl import (
    missing_for_voyage, assign_containers_to_voyage, sync_order_status, BL_MODE_PER_CONTAINER, BL_MODE_PER_ORDER,
    confirm_arrival, cancel_arrival, local_today, port_letter, ROUTE_SKIP,
)

templates = Jinja2Templates(directory="app/templates")
templates.env.globals["missing_for_voyage"] = missing_for_voyage
templates.env.globals["today"] = local_today

CONTAINER_VIEWS = ("arrival", "active", "planned", "cancelled", "all")

# Связи, которые нужны шаблону containers/container_row.html
ROW_OPTIONS = (
    joinedload(Container.equipment),
    joinedload(Container.voyage),
    joinedload(Container.order).options(
        joinedload(CargoOrder.owner).joinedload(User.company),
        joinedload(CargoOrder.port_of_loading),
        joinedload(CargoOrder.port_of_discharge),
    ),
)


def parse_date(value) -> Optional[date]:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def direction_key(order: Optional[CargoOrder]) -> str:
    """Ключ направления для группировки и фильтра: «pol_id-pod_id» или «none» (без заявки)."""
    return f"{order.pol_id}-{order.pod_id}" if order else "none"


def group_by_direction(containers, voyages) -> list[dict]:
    """Раскладывает контейнеры по направлениям (маршрут заявки). У каждой группы — подходящие рейсы.

    Порядок: сначала из Владивостока, затем остальные, по названию; «Без заявки» — в конце.
    """
    groups: dict[str, dict] = {}
    for con in containers:
        order = con.order
        key = direction_key(order)
        group = groups.get(key)
        if group is None:
            if order:
                pol, pod = order.port_of_loading, order.port_of_discharge
                title = f"{pol.name if pol else '—'} → {pod.name if pod else '—'}"
                sort_key = (0 if port_letter(pol) == "V" else 1, title)
                group_voyages = [
                    v for v in voyages
                    if v.departure_port_id == order.pol_id and v.destination_port_id == order.pod_id
                ]
            else:
                title, sort_key, group_voyages = "Без заявки", (2, ""), []
            group = groups[key] = {
                "key": key, "title": title, "sort": sort_key,
                "containers": [], "voyages": group_voyages,
            }
        group["containers"].append(con)
    return sorted(groups.values(), key=lambda g: g["sort"])


async def render_containers_list(
    request: Request,
    db: AsyncSession,
    view: str = "active",
    report: Optional[dict] = None,
    direction: str = "",
):
    """Список контейнеров, сгруппированный по направлениям.

    view: arrival — ждут приёма на терминал, active — свободные (не в рейсе),
    planned — распланированные, cancelled — отменённые, all — все.
    direction: ключ направления («pol_id-pod_id» / «none») — показать только его; пусто — все.
    """
    if view not in CONTAINER_VIEWS:
        view = "active"
    db.expire_all()

    query = select(Container).options(*ROW_OPTIONS).order_by(Container.id.desc())
    if view == "arrival":
        query = query.join(CargoOrder, Container.order_id == CargoOrder.id).where(
            Container.voyage_id.is_(None),
            Container.is_cancelled.isnot(True),
            Container.arrived_at.is_(None),
            CargoOrder.is_valid == True,
            CargoOrder.status != "draft",
        )
    elif view == "active":
        query = query.where(Container.voyage_id.is_(None), Container.is_cancelled.isnot(True))
    elif view == "planned":
        query = query.where(Container.voyage_id.isnot(None), Container.is_cancelled.isnot(True))
    elif view == "cancelled":
        query = query.where(Container.is_cancelled == True)

    result = await db.execute(query)
    containers = result.scalars().unique().all()

    # Рейсы для группового переноса: предстоящие и недавно ушедшие
    voyages_result = await db.execute(
        select(Voyage)
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
        )
        .where(or_(Voyage.departure_date.is_(None), Voyage.departure_date >= date.today() - timedelta(days=14)))
        .order_by(Voyage.departure_date)
    )
    voyages = voyages_result.scalars().all()

    all_groups = group_by_direction(containers, voyages)
    # Фильтр: список направлений строится по всем контейнерам вкладки, показывается выбранное
    directions = [(g["key"], g["title"], len(g["containers"])) for g in all_groups]
    groups = [g for g in all_groups if g["key"] == direction] if direction else all_groups

    return templates.TemplateResponse(
        name="containers/containers_list.html",
        request=request,
        context={
            "groups": groups,
            "directions": directions,
            "direction": direction,
            "total": sum(len(g["containers"]) for g in groups),
            "view": view,
            "report": report,
        },
    )


@router.get("/", response_class=HTMLResponse)
async def list_containers(
    request: Request,
    view: str = "active",
    direction: str = "",
    db: AsyncSession = Depends(get_db)
):
    """
    Основной эндпоинт. 
    Если запрос от HTMX (hx-request), отдаем только кусок таблицы.
    Если обычный — полную страницу.
    """
    # Проверяем заголовок HTMX
    if request.headers.get("HX-Request"):
        return await render_containers_list(request, db, view=view, direction=direction)

    return templates.TemplateResponse(name="containers/containers_page.html", request=request, context={})


@router.post("/assign-voyage", response_class=HTMLResponse)
async def assign_voyage(
    request: Request,
    voyage_id: Optional[int] = Form(None),
    container_ids: list[int] = Form([]),
    bl_mode: str = Form(BL_MODE_PER_CONTAINER),
    view: str = Form("active"),
    direction: str = Form(""),
    db: AsyncSession = Depends(get_db)
):
    """Групповой перенос выбранных контейнеров в рейс с выдачей номеров коносаментов.

    Здесь контейнер с другим маршрутом заявки не ставится (пропускается): панель каждого блока
    предлагает только рейсы своего направления. Осознанно поставить в рейс другого маршрута
    можно со страницы рейса («Показать все маршруты»), с подтверждением.
    """
    if bl_mode not in (BL_MODE_PER_CONTAINER, BL_MODE_PER_ORDER):
        bl_mode = BL_MODE_PER_CONTAINER
    if not voyage_id:
        report = {"assigned": 0, "skipped": [], "warnings": [], "error": "Выберите рейс"}
    else:
        report = await assign_containers_to_voyage(
            db, voyage_id, container_ids, bl_mode, route_policy=ROUTE_SKIP,
        )
    return await render_containers_list(request, db, view=view, report=report, direction=direction)


@router.post("/arrival", response_class=HTMLResponse)
async def confirm_arrival_bulk(
    request: Request,
    container_ids: list[int] = Form([]),
    arrived_at: Optional[str] = Form(None),
    view: str = Form("arrival"),
    direction: str = Form(""),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_staff),
):
    """Групповое подтверждение поступления выбранных контейнеров на терминал."""
    report = await confirm_arrival(db, container_ids, parse_date(arrived_at), current_user.id)
    return await render_containers_list(request, db, view=view, report=report, direction=direction)


async def _render_arrival(request: Request, db: AsyncSession, container_id: int, row: bool, error: Optional[str]):
    """Ответ на отметку поступления: строка списка контейнеров или только блок поступления."""
    db.expire_all()
    result = await db.execute(select(Container).options(*ROW_OPTIONS).where(Container.id == container_id))
    container = result.scalars().first()
    if not container:
        raise HTTPException(status_code=404, detail="Контейнер не найден")
    if row:
        return templates.TemplateResponse(
            name="containers/container_row.html", request=request,
            context={"container": container, "arrival_error": error},
        )
    return templates.TemplateResponse(
        name="partials/arrival_cell.html", request=request,
        context={"con": container, "arrival_error": error},
    )


@router.post("/{container_id}/arrival", response_class=HTMLResponse)
async def confirm_arrival_one(
    container_id: int,
    request: Request,
    row: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_staff),
):
    """Подтверждение поступления одного контейнера (из строки списка или со страницы заявки)."""
    form = await request.form()
    raw = form.get(f"arrived_at_{container_id}") or form.get("arrived_at")
    arrived_at = parse_date(raw)
    if raw and not arrived_at:
        error = "Неверная дата"
    else:
        report = await confirm_arrival(db, [container_id], arrived_at, current_user.id)
        error = report["error"] or ("; ".join(report["skipped"]) or None)
    return await _render_arrival(request, db, container_id, row, error)


@router.post("/{container_id}/arrival/cancel", response_class=HTMLResponse)
async def cancel_arrival_one(
    container_id: int,
    request: Request,
    row: bool = False,
    db: AsyncSession = Depends(get_db),
):
    error = await cancel_arrival(db, container_id)
    return await _render_arrival(request, db, container_id, row, error)


@router.get("/{container_id}/edit", response_class=HTMLResponse)
async def edit_container_form(
    container_id: int, 
    request: Request, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user) # Защита, если нужна
):
    # Достаем контейнер из базы
    result = await db.execute(select(Container).where(Container.id == container_id))
    container = result.scalars().first()
    
    if not container:
        return HTMLResponse("Контейнер не найден", status_code=404)

    # Рендерим модалку и передаем туда объект контейнера для предзаполнения полей
    return templates.TemplateResponse(
        name="containers/container_edit_modal.html",
        request=request,
        context={"container": container}
    )

@router.post("/{container_id}/edit", response_class=HTMLResponse)
async def update_container(
    container_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user) # Ваша защита ролей
):
    # Достаем контейнер
    result = await db.execute(select(Container).where(Container.id == container_id))
    container = result.scalars().first()
    if not container:
        raise HTTPException(status_code=404, detail="Контейнер не найден")

    # Читаем данные из формы
    form = await request.form()
    
    # Обновляем поля модели
    container.container_number = form.get("container_number", "").strip()
    container.weight_gross = int(float(form.get("weight_gross") or 0))
    container.pieces = int(float(form.get("pieces") or 0))
    container.seal = form.get("seal", "").strip() or None
    container.pin_code = form.get("pin_code", "").strip() or None
    container.cargo_description = form.get("cargo_description", "").strip() or None
    
    # valid_number выставляется автоматически в модели при присвоении container_number

    await db.commit()
    await db.refresh(container) # Чтобы подтянулись связанные объекты (например, order)
    query = (
        select(Container)
            .options(
                joinedload(Container.equipment),
                joinedload(Container.voyage),
                joinedload(Container.order)
                    .joinedload(CargoOrder.owner)
                    .joinedload(User.company)
            )
            .where(Container.id == container_id)
    )
    result = await db.execute(query)
    container = result.scalars().first()
    # Рендерим обратно ИМЕННО ОДНУ СТРОКУ таблицы с новыми данными
    response = templates.TemplateResponse(
        name="containers/container_row.html",  # Вынесите верстку <tr> в отдельный файлик строки
        request=request,
        context={"container": container}
    )
    
    # Вешаем триггер на закрытие модалки
    response.headers["HX-Trigger"] = "closeModal" 
    return response

@router.post("/{container_id}/cancel", response_class=HTMLResponse)
async def cancel_container(
    request: Request,
    container_id: int,
    cancel_reason: str = Form(...),
    db: AsyncSession = Depends(get_db)
):
    """
    HTMX-эндпоинт для отмены контейнера.
    Возвращает ТОЛЬКО одну обновленную строку `tr`, которая заменит старую в браузере.
    """
    query = (
        select(Container)
        .where(Container.id == container_id)
        .options(
            joinedload(Container.equipment),
            joinedload(Container.voyage),
            joinedload(Container.order)
                .joinedload(CargoOrder.owner)
                .joinedload(User.company)
        )
    )
    result = await db.execute(query)
    container = result.scalar_one_or_none()
    
    if not container:
        return HTMLResponse(status_code=404, content="Контейнер не найден")
        
    # Обновляем поля модели
    container.is_cancelled = True
    container.cancel_reason = cancel_reason
    container.cancelled_at = datetime.utcnow()
    # container.cancelled_by_id = current_user.id # Если есть авторизация
    
    await sync_order_status(db, [container.order_id])
    await db.commit()
    await db.refresh(container)
    
    # Возвращаем только одну строчку! HTMX заменит её по id автоматически (Outer HTML)
    return templates.TemplateResponse(
        name="containers/container_row.html", 
        request=request,
        context={"container": container}
    )

@router.post("/{container_id}/restore", response_class=HTMLResponse)
async def restore_container(
    request: Request,
    container_id: int,
    db: AsyncSession = Depends(get_db)
):
    # 1. Загружаем контейнер со всей цепочкой связей для Jinja
    query = (
        select(Container)
        .where(Container.id == container_id)
        .options(
            joinedload(Container.equipment),
            joinedload(Container.voyage),
            joinedload(Container.order)
                .joinedload(CargoOrder.owner)
                .joinedload(User.company)
        )
    )
    result = await db.execute(query)
    container = result.scalar_one_or_none()
    
    if not container:
        return HTMLResponse(status_code=404, content="Контейнер не найден")
        
    # 2. Сбрасываем флаги отмены
    container.is_cancelled = False
    container.cancel_reason = None
    container.cancelled_at = None
    container.cancelled_by_id = None
    
    # 3. Сохраняем в PostgreSQL
    await sync_order_status(db, [container.order_id])
    await db.commit()
    
    # 4. Возвращаем ожившую строку таблицы обратно в HTMX
    return templates.TemplateResponse(
        name="containers/container_row.html", 
        request=request,
        context={"container": container}
    )