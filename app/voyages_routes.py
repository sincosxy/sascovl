from fastapi import APIRouter, FastAPI, Depends, HTTPException, status, Request, Response, Form, BackgroundTasks, Query
from fastapi.responses import JSONResponse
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
from fastapi.responses import HTMLResponse, RedirectResponse
from typing import List, Optional
from datetime import datetime, date, timedelta
import httpx, html, json
from xhtml2pdf import pisa
from io import BytesIO
from app.config import settings
fit = settings.FIT



templates = Jinja2Templates(directory="app/templates")



templates.env.filters["vlad_time"] = format_vladivostok_time

from app.bl import (
    missing_for_voyage, assign_containers_to_voyage, sync_order_status, remove_container_from_voyage, bl_prefix,
    BL_MODE_PER_CONTAINER, BL_MODE_PER_ORDER, ROUTE_ALLOW, ROUTE_CONFIRM,
)

templates.env.globals["missing_for_voyage"] = missing_for_voyage

router = APIRouter(prefix="/voyages", dependencies=[Depends(require_staff)], redirect_slashes=False, tags=["Operator Voyages"])

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/login")

@router.get("/", response_class=HTMLResponse)
async def list_voyages(request: Request, db: AsyncSession = Depends(get_db)):
    """Выводит список всех рейсов с предзагруженными связями для шаблона."""
    
    # Добавляем options(selectinload(...)) для всех связанных таблиц
    stmt = (
        select(Voyage)
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
            selectinload(Voyage.containers)
        )
        .order_by(Voyage.departure_date.desc()) # Сортируем: свежие рейсы сверху
    )
    
    result = await db.execute(stmt)
    voyages = result.scalars().all()
    return templates.TemplateResponse(
        name = "voyages/table_rows.html",
        request=request,
        context={"voyages": voyages}
    )

@router.get("/{voyage_id}/edit", response_class=HTMLResponse)
async def edit_voyage_form(request: Request, voyage_id: int, db: AsyncSession = Depends(get_db)):
    # Загружаем рейс вместе со связанным судном, чтобы отобразить его имя в инпуте
    result = await db.execute(
        select(Voyage)
        .options(selectinload(Voyage.vessel))
        .where(Voyage.id == voyage_id)
    )
    voyage = result.scalar_one_or_none()
    
    if not voyage:
        raise HTTPException(status_code=404, detail="Рейс не найден")
    
    # Также нам нужны списки портов для выпадающих списков select
    ports_result = await db.execute(select(Port).order_by(Port.name))
    ports = ports_result.scalars().all()
    
    # Рендерим ту же самую форму, но передаем объект voyage
    return templates.TemplateResponse(
        name="voyages/form.html", 
        request=request,
        context={
            "voyage": voyage, 
            "ports": ports
        }
    )

@router.get("/schedule-modal", response_class=HTMLResponse)
async def get_schedule_modal(request: Request, db: AsyncSession = Depends(get_db)):
    # 1. Получаем список всех активных портов для селектов POL/POD
    ports_result = await db.execute(select(Port).order_by(Port.name))
    ports = ports_result.scalars().all()
    
    # 2. Рендерим и возвращаем HTML-код модалки по новому стандарту
    return templates.TemplateResponse(
        name="voyages/schedule_modal.html",
        request=request,
        context={"ports": ports, "today":date.today().isoformat()}
    )

@router.post("/import-schedule")
async def import_schedule(
    request: Request,
    selected_voyages: list[str] = Form([]), 
    pol_id: int = Form(...),
    pod_id: int = Form(...),
    order_id: Optional[int] = Form(None),
    db: AsyncSession = Depends(get_db)  # Используем AsyncSession
):
    inserted_voyages = []
    
    for item in selected_voyages:
        # Парсим строку параметров
        date_from_str, date_to_str, vessel_name, voyage_number = item.split('|')
        clean_vessel_name = vessel_name.strip()
        clean_voyage_number = voyage_number.strip()
        
        # 1. Асинхронный запрос SQLAlchemy 2.0 для проверки судна (регистронезависимо)
        stmt = select(Vessel).where(Vessel.name.ilike(clean_vessel_name))
        result = await db.execute(stmt)
        vessel = result.scalars().first()
        
        if not vessel:
            # Если судна нет — создаем
            vessel = Vessel(name=clean_vessel_name)
            db.add(vessel)
            await db.flush()  # Асинхронно генерируем vessel.id в БД

        voyage_stmt = select(Voyage).where(
            Voyage.vessel_id == vessel.id,
            Voyage.departure_port_id == pol_id,
            Voyage.destination_port_id == pod_id,
            Voyage.number == clean_voyage_number
        )

        voyage_result = await db.execute(voyage_stmt)
        existing_voyage = voyage_result.scalars().first()
        
        if existing_voyage:
            # Если рейс найден — просто пропускаем итерацию, не добавляя дубликат
            continue

        # Парсим даты
        date_from = datetime.strptime(date_from_str, "%d.%m.%Y").date()
        date_to = datetime.strptime(date_to_str, "%d.%m.%Y").date()
        
        # 2. Создаем рейс
        new_voyage = Voyage(
            vessel_id=vessel.id,
            number=voyage_number.strip(),
            voyage_date=date_from,
            departure_date=date_from,
            arrival_date=date_to,
            departure_port_id=pol_id,
            destination_port_id=pod_id
        )
        db.add(new_voyage)
        inserted_voyages.append(new_voyage)
        
    # Фиксируем транзакцию в базе данных
    await db.commit()
    
    # 3. Подгружаем связанные объекты Vessel для корректного рендеринга строк таблицы
    # (чтобы внутри vessel_row.html работал вызов типа {{ voyage.vessel.name }})
    #for voyage in inserted_voyages:
    #    await db.refresh(voyage, ["vessel"])
    voyage_ids = [v.id for v in inserted_voyages]
    
    stmt = (
        select(Voyage)
        .where(Voyage.id.in_(voyage_ids))
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
            selectinload(Voyage.containers)
        )
    )
    result = await db.execute(stmt)

    inserted_voyages = result.scalars().all()


    
    # 4. Рендерим HTML-строки для отправки в HTMX
    response_html = ""
    for voyage in inserted_voyages:
        # Корректный TemplateResponse по новому стандарту FastAPI
        rendered_row = templates.TemplateResponse(
            name="voyages/vessel_row.html",
            request=request,
            context={"voyage": voyage}
        ).body.decode("utf-8")
        response_html += rendered_row
        
    # Возвращаем результат и триггерим закрытие модалки на фронтенде
    response = Response(content=response_html, media_type="text/html")
    response.headers["HX-Trigger"] = "close-voyage-modal"
    
    return response



@router.get("/new", response_class=HTMLResponse)
async def new_voyage_form(request: Request, db: AsyncSession = Depends(get_db)):
    """Отдает HTML-форму создания нового рейса с заполненными списками судов и портов."""
    
    # 1. Получаем список всех судов из базы
    vessels_result = await db.execute(select(Vessel).order_by(Vessel.name))
    vessels = vessels_result.scalars().all()
    
    # 2. Получаем список всех портов из базы
    ports_result = await db.execute(select(Port).order_by(Port.name))
    ports = ports_result.scalars().all()
    
    # 3. Рендерим шаблон формы. 
    # Передаем voyage=None, чтобы форма поняла, что это СОЗДАНИЕ, а не редактирование.
    return templates.TemplateResponse(
        name="voyages/form.html", 
        request=request,
        context={
            "request": request, 
            "vessels": vessels, 
            "ports": ports, 
            "voyage": None
        }
    )

@router.get("/vessels/search", response_class=HTMLResponse)
async def search_vessels(request: Request, db: AsyncSession = Depends(get_db)):
    # Забираем поисковый запрос (первый параметр q)
    search_query = next(iter(request.query_params.values()), "").strip()
    
    if not search_query:
        # База пустая или поле пустое — выводим топ по использованию
        query = (
            select(Vessel)
            .order_by(Vessel.last_used_at.desc(), Vessel.voyage_count.desc())
            .limit(5)
        )
        result = await db.execute(query)
        vessels = result.scalars().all()
        
        return templates.TemplateResponse(
            name="voyages/vessel_search_results.html",
            request=request,
            context={"vessels": vessels, "is_history": True, "search_query": search_query}
        )
    
    # Сценарий Б: Оператор вводит текст — ищем по подстроке
    query = (
        select(Vessel)
        .where((Vessel.name.ilike(f"%{search_query}%")) | (Vessel.name_eng.ilike(f"%{search_query}%")))
        .limit(5)
    )
    result = await db.execute(query)
    vessels = result.scalars().all()

    return templates.TemplateResponse(
        name="voyages/vessel_search_results.html", 
        request=request,
        context={"vessels": vessels, "is_history": False, "search_query": search_query}
    )

@router.post("/", response_class=HTMLResponse)
async def create_voyage(
    request: Request,
    number: str = Form(...),
    voyage_date: date = Form(...),
    departure_date: date = Form(...),
    arrival_date: date = Form(...),
    vessel_id: int = Form(...),  # Приходит из скрытого поля формы
    departure_port_id: int = Form(...),
    destination_port_id: int = Form(...),
    db: AsyncSession = Depends(get_db)
):
    # 1. Загружаем судно, чтобы обновить его счетчики оптимизации
    vessel_result = await db.execute(select(Vessel).where(Vessel.id == vessel_id))
    vessel = vessel_result.scalar_one_or_none()
    
    if vessel:
        vessel.voyage_count += 1
        vessel.last_used_at = datetime.now()  # Записываем время использования

    # 2. Создаем сам рейс
    db_voyage = Voyage(
        number=number,
        voyage_date=voyage_date,
        departure_date=departure_date,
        arrival_date=arrival_date,
        vessel_id=vessel_id,
        departure_port_id=departure_port_id,
        destination_port_id=destination_port_id
    )
    db.add(db_voyage)
    
    # Сохраняем всё в базу одной транзакцией
    await db.commit()
    
    # 3. Подгружаем связи для корректного рендеринга строки таблицы (иначе Jinja2 выдаст ошибку)
    stmt = (
        select(Voyage)
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
            selectinload(Voyage.containers)
        )
        .where(Voyage.id == db_voyage.id)
    )
    fresh_voyage_result = await db.execute(stmt)
    fresh_voyage = fresh_voyage_result.scalar_one()

    # Возвращаем ОДНУ новую HTML-строку. 
    # HTMX сам вставит её в конец таблицы благодаря hx-swap="beforeend"
    response = templates.TemplateResponse(
        name = "voyages/vessel_row.html",
        request = request,
        context = {"voyage": fresh_voyage}
    )
    response.headers["HX-Trigger"] = "close-voyage-modal"
    return response


@router.get("/vessels/new", response_class=HTMLResponse)
async def new_vessel_form(request: Request, q: str = Query(default="", alias="vessel_display_name")):
    """Открывает мини-модалку добавления судна, предзаполняя название."""
    return templates.TemplateResponse(
        name="voyages/vessel_form.html",
        request=request,
        context={"preset_name": q}
    )

# POST: Сохранить судно
@router.post("/vessels/", response_class=HTMLResponse)
async def create_vessel(
    request: Request,
    name: str = Form(...),
    name_eng: str = Form(...),
    description: str = Form(default=None),
    db: AsyncSession = Depends(get_db)
):
    new_vessel = Vessel(name=name, name_eng=name_eng, description=description)
    db.add(new_vessel)
    await db.commit()
    await db.refresh(new_vessel)

    trigger_data = {
        "vesselCreated": {
            "id": new_vessel.id,
            "name": f"{new_vessel.name}"# ({new_vessel.name_eng})"
        }
    }

    
    return HTMLResponse(content="", headers={"HX-Trigger": json.dumps(trigger_data)})


# --- 3. ОБНОВЛЕНИЕ ДАННЫХ РЕЙСА (PUT) ---
@router.put("/{voyage_id}", response_class=HTMLResponse)
async def update_voyage(
    request: Request,
    voyage_id: int,
    number: str = Form(...),
    vessel_id: int = Form(...),
    departure_port_id: int = Form(...),
    destination_port_id: int = Form(...),
    voyage_date: str = Form(...),       # Принимаем как строку, парсим при необходимости
    departure_date: str = Form(...),
    arrival_date: str = Form(...),
    db: AsyncSession = Depends(get_db)
):
    # Находим редактируемый рейс
    result = await db.execute(select(Voyage).where(Voyage.id == voyage_id))
    voyage = result.scalar_one_or_none()
    
    if not voyage:
        raise HTTPException(status_code=404, detail="Рейс не найден")
    
    # Обновляем поля модели
    voyage.number = number
    voyage.vessel_id = vessel_id
    voyage.departure_port_id = departure_port_id
    voyage.destination_port_id = destination_port_id
    
    # Если в БД используются типы Date, не забудьте преобразовать строку из формы:
    # from datetime import datetime
    # voyage.departure_date = datetime.strptime(departure_date, "%Y-%m-%d").date()
    voyage.voyage_date = voyage_date
    voyage.departure_date = departure_date
    voyage.arrival_date = arrival_date
    
    await db.commit()
    
    # Подгружаем связанные объекты (судно, порты) для корректного рендеринга строки таблицы
    updated_result = await db.execute(
        select(Voyage)
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
            selectinload(Voyage.containers) # Чтобы length работал корректно
        )
        .where(Voyage.id == voyage_id)
    )
    updated_voyage = updated_result.scalar_one()
    
    # Возвращаем обновленный кусок строки. HTMX заменит старую строку новой благодаря outerHTML
    return templates.TemplateResponse(
        name="voyages/vessel_row.html", 
        request=request,
        context={"voyage": updated_voyage},
        headers={"HX-Trigger": "close-voyage-modal"} # Закрываем модалку после сохранения
    )

@router.delete("/{voyage_id}", response_class=HTMLResponse)
async def delete_voyage(voyage_id: int, db: AsyncSession = Depends(get_db)):
    # Ищем рейс в базе данных
    result = await db.execute(select(Voyage).where(Voyage.id == voyage_id))
    voyage = result.scalar_one_or_none()
    
    if not voyage:
        raise HTTPException(status_code=404, detail="Рейс не найден")
    
    # Контейнеры рейса возвращаем в активные: снимаем рейс и номер коносамента
    affected = await db.execute(
        select(Container.order_id).where(Container.voyage_id == voyage_id).distinct()
    )
    affected_order_ids = [row[0] for row in affected.all()]
    await db.execute(
        update(Container)
        .where(Container.voyage_id == voyage_id)
        .values(voyage_id=None, bl_number=None)
    )
    await sync_order_status(db, affected_order_ids)

    # Удаляем и фиксируем
    await db.delete(voyage)
    await db.commit()
    
    # HTMX ожидает пустой ответ или статус 200, чтобы удалить hx-target элемент из DOM
    return HTMLResponse(content="", status_code=status.HTTP_200_OK)


# --- 4. СОСТАВ РЕЙСА: КОНТЕЙНЕРЫ И КОНОСАМЕНТЫ ---
async def render_voyage_containers(
    request: Request,
    voyage_id: int,
    db: AsyncSession,
    show_all: bool = False,
    report: Optional[dict] = None,
):
    """Страница рейса: контейнеры в рейсе + активные контейнеры, которые можно в него поставить."""
    db.expire_all()
    result = await db.execute(
        select(Voyage)
        .options(
            selectinload(Voyage.vessel),
            selectinload(Voyage.departure_port),
            selectinload(Voyage.destination_port),
        )
        .where(Voyage.id == voyage_id)
    )
    voyage = result.scalar_one_or_none()
    if not voyage:
        raise HTTPException(status_code=404, detail="Рейс не найден")

    container_options = (
        joinedload(Container.equipment),
        joinedload(Container.order).options(
            joinedload(CargoOrder.owner).joinedload(User.company),
            joinedload(CargoOrder.port_of_loading),
            joinedload(CargoOrder.port_of_discharge),
            joinedload(CargoOrder.shipper),
            joinedload(CargoOrder.consignee),
        ),
    )

    result = await db.execute(
        select(Container)
        .options(*container_options)
        .where(Container.voyage_id == voyage_id)
        .order_by(Container.bl_number, Container.id)
    )
    loaded = result.scalars().all()

    # Свободные контейнеры: не отменены, не в рейсе, заявка подтверждена и не отменена
    available_query = (
        select(Container)
        .join(CargoOrder, Container.order_id == CargoOrder.id)
        .options(*container_options)
        .where(
            Container.voyage_id.is_(None),
            Container.is_cancelled.isnot(True),
            CargoOrder.is_valid == True,
            CargoOrder.status != "draft",
        )
        .order_by(Container.order_id, Container.id)
    )
    if not show_all:
        available_query = available_query.where(
            CargoOrder.pol_id == voyage.departure_port_id,
            CargoOrder.pod_id == voyage.destination_port_id,
        )
    result = await db.execute(available_query)
    available = result.scalars().all()

    prefix, pod_letter, prefix_error = bl_prefix(voyage)

    return templates.TemplateResponse(
        name="voyages/voyage_containers.html",
        request=request,
        context={
            "voyage": voyage,
            "loaded": loaded,
            "available": available,
            "show_all": show_all,
            "report": report,
            "bl_example": f"{prefix}001{pod_letter}" if prefix else None,
            "bl_error": prefix_error,
        },
    )


@router.get("/{voyage_id}/containers", response_class=HTMLResponse)
async def voyage_containers(
    request: Request,
    voyage_id: int,
    show_all: bool = False,
    db: AsyncSession = Depends(get_db),
):
    return await render_voyage_containers(request, voyage_id, db, show_all=show_all)


@router.post("/{voyage_id}/containers", response_class=HTMLResponse)
async def add_containers_to_voyage(
    request: Request,
    voyage_id: int,
    container_ids: list[int] = Form([]),
    bl_mode: str = Form(BL_MODE_PER_CONTAINER),
    show_all: bool = Form(False),
    allow_route_mismatch: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Групповая постановка выбранных контейнеров в рейс с выдачей номеров коносаментов.

    Контейнеры с другим маршрутом заявки ставятся только после подтверждения оператора
    (повторная отправка с allow_route_mismatch=true).
    """
    if bl_mode not in (BL_MODE_PER_CONTAINER, BL_MODE_PER_ORDER):
        bl_mode = BL_MODE_PER_CONTAINER
    report = await assign_containers_to_voyage(
        db, voyage_id, container_ids, bl_mode,
        route_policy=ROUTE_ALLOW if allow_route_mismatch else ROUTE_CONFIRM,
    )
    return await render_voyage_containers(request, voyage_id, db, show_all=show_all, report=report)


@router.post("/{voyage_id}/containers/remove", response_class=HTMLResponse)
async def remove_containers_from_voyage(
    request: Request,
    voyage_id: int,
    container_ids: list[int] = Form([]),
    show_all: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Снимает контейнеры с рейса: они возвращаются в активные, номер коносамента сбрасывается."""
    removed = 0
    for container_id in container_ids:
        if await remove_container_from_voyage(db, voyage_id, container_id):
            removed += 1
    report = {"assigned": 0, "removed": removed, "skipped": [], "warnings": [], "error": None}
    if not removed:
        report["error"] = "Не выбрано ни одного контейнера"
    return await render_voyage_containers(request, voyage_id, db, show_all=show_all, report=report)


@router.post("/{voyage_id}/containers/{container_id}/bl", response_class=HTMLResponse)
async def set_container_bl(
    request: Request,
    voyage_id: int,
    container_id: int,
    bl_number: str = Form(""),
    show_all: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """Ручная правка номера коносамента у контейнера в рейсе."""
    result = await db.execute(
        select(Container).where(Container.id == container_id, Container.voyage_id == voyage_id)
    )
    container = result.scalars().first()
    if not container:
        raise HTTPException(status_code=404, detail="Контейнер не найден в этом рейсе")
    container.bl_number = bl_number.strip() or None
    await db.commit()
    return await render_voyage_containers(request, voyage_id, db, show_all=show_all)
