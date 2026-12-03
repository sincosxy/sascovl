from fastapi import FastAPI, Depends, HTTPException, status, Request, Response, Form, BackgroundTasks
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse, RedirectResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm 
from app.helpers import validate_container_number, get_schedule, format_vladivostok_time, parse_datetime
from app.voyages_routes import router as voyages_router
from app.customer_routes import router as customer_router
from app.containers_routes import router as containers_router
from app.admin_routes import router as admin_router
from app.db import engine, Base, get_db, dadatoken
from sqlalchemy import select, delete , update, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, joinedload
from app.models import User, Counterparty, CargoOrder, UserRole, Port, TransportType, Equipment, Container, Company, CargoItem, Voyage
from app.auth import verify_password, create_access_token, get_current_user, hash_password, require_staff
from app.schemas import Token, UserLogin, CounterpartyCreate, CounterpartyRead, OrderRead, UserCreate
from fastapi.templating import Jinja2Templates

from typing import List, Optional
from datetime import datetime, date, timedelta
import httpx, html
from xhtml2pdf import pisa
from io import BytesIO

from app.bl import (
    notify_owner, notify_staff, notify_staff_about_seal, container_label, local_today,
    sync_order_status, STATUS_IN_PROGRESS, STATUS_EXECUTING, client_can_cancel,
)
from app.config import settings
fit = settings.FIT

import io
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders

SMTP_SERVER = "smtp.mail.ru"
SMTP_PORT = 25
SMTP_USER = "example@mail.ru"
SMTP_PASSWORD = "password"


templates = Jinja2Templates(directory="app/templates")


templates.env.filters["vlad_time"] = format_vladivostok_time
templates.env.globals["today"] = local_today
templates.env.globals["client_can_cancel"] = client_can_cancel

app = FastAPI(title="CargoFlow API")#, dependencies=[Depends(verify_auth_cookie)])



oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/login")


def ensure_editable(order: CargoOrder) -> None:
    """Клиент может менять заявку только пока она черновик и не отменена."""
    if order.status != "draft" or not order.is_valid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Заявка уже отправлена и недоступна для изменения"
        )


app.include_router(voyages_router)
app.include_router(containers_router)
app.include_router(customer_router)
app.include_router(admin_router)

@app.get("/", response_class=HTMLResponse)
async def home(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        user = await get_current_user(request, db)
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={"user": user}
        )
    except HTTPException:
        return RedirectResponse(url="/login")

@app.get('/favicon.ico', include_in_schema=False)
async def favicon():
    return FileResponse('favicon.svg')

@app.on_event("startup")
async def startup():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    
@app.get("/me")
async def read_user_me(token: str = Depends(oauth2_scheme)):
    return {"token": token, "info": "This route is seen by lock only"}


@app.post("/api/logout")
async def logout():#response: Response):
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(key="access_token", path="/")
    return response

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html")

@app.post("/api/login")
async def login_browser(
    request: Request,
    response: Response, 
    form_data: OAuth2PasswordRequestForm = Depends(), 
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(User).filter(User.email == form_data.username))
    user = result.scalars().first()

    is_htmx = request.headers.get("HX-Request") == "true"

    if not user or not verify_password(form_data.password, user.hashed_password):
        if  is_htmx:
        #raise HTTPException(status_code=401, detail="Error")
            return HTMLResponse(
                content="Неверный email или пароль", 
                status_code=200 # Важно оставить 200, чтобы HTMX обработал ответ
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Неверный email или пароль"
            )
        
    if not user.is_active:
        if is_htmx:
            return HTMLResponse(
                content="Учетная запись деактивирована. Обратитесь в поддержку.", 
                status_code=200 # HTMX выведет этот текст пользователю
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, # Для API логичнее 403 (Запрещено)
                detail="Учетная запись деактивирована"
            )
        
    token = create_access_token(data={"sub": user.email, "role": user.role.value})
    # Secure-флаг ставим, когда запрос пришёл по HTTPS (напрямую или через reverse proxy)
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    )
    if is_htmx:
        res = Response()
        res.headers["HX-Redirect"] = "/" # Это заставит браузер перейти на главную
    else:
        res = JSONResponse(content={"access_token": token, "token_type": "bearer"})
    res.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        secure=is_https,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    return res


@app.get("/api/v1/schedule/view", response_class=HTMLResponse)
async def schedule_view(pol_id: int = None, pod_id: int = None, order_id: int = None, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    # Если выбраны не оба порта, ничего не показываем
    if not pol_id or not pod_id or not order_id:
        return ""
    # 1. Находим названия портов по ID в вашей базе (для функции get_schedule)
    # pol_name = db.get_port(pol_id).name ...
    result = await db.execute(select(Port).where(Port.id == pol_id))
    port_from = result.scalar_one_or_none()
    result = await db.execute(select(Port).where(Port.id == pod_id))
    port_to = result.scalar_one_or_none()
    if not port_from or not port_to:
        return ""
    order_query = select(CargoOrder).where(CargoOrder.id == order_id)
    if current_user.role == UserRole.USER:
        order_query = order_query.where(CargoOrder.owner_id == current_user.id)
    result_order = await db.execute(order_query)
    order = result_order.scalar_one_or_none()
    # 2. Вызываем FESCO API
    if not order or not order.loading_date:
        # Если даты в базе нет, используем текущую как запасной вариант
        search_date = datetime.now().strftime("%Y-%m-%d")
    else:
        # Приводим дату из БД (datetime/date) к строке нужного формата
        search_date = order.loading_date.strftime("%Y-%m-%d")
    pol_name = port_from.name
    pod_name = port_to.name
    data = get_schedule(token=fit, date_from=search_date, from_loc=pol_name, to_loc=pod_name)

    if not data or not data.get('data'):
        return "<div class='p-3 text-sm text-amber-600 bg-amber-50 rounded'>Рейсы не найдены</div>"

    # Обертываем всё в форму HTMX, которая отправит выбранные чекбоксы на бэкенд
    html = """
    <form hx-post="/voyages/import-schedule" 
          hx-target="#voyages-table-body" 
          hx-swap="beforeend"
          class="space-y-4 w-full">
    <div class="space-y-2 max-h-[300px] overflow-y-auto pr-1">

    """
    html += f'<input type="hidden" name="pol_id" value="{pol_id}">'
    html += f'<input type="hidden" name="pod_id" value="{pod_id}">'
    for idx, ship in enumerate(data['data'][0]['schedule']):
        # Кодируем данные рейса в value чекбокса, чтобы бэкенд мог их прочитать
        # Формат: dateFrom|dateTo|transportName|voyageNumber
        v_value = f"{ship['dateFrom']}|{ship['dateTo']}|{ship['transportName']}|{ship['voyageNumber']}"
        
        html += f"""
        <label class="p-3 border border-gray-200 rounded-lg bg-white shadow-xs flex justify-between items-center text-sm hover:bg-gray-50/50 cursor-pointer transition select-none">
            <div class="flex items-center gap-3">
                <!-- Чекбокс для выбора -->
                <input type="checkbox" name="selected_voyages" value="{v_value}" 
                       class="w-4 h-4 text-blue-600 border-gray-300 rounded-sm focus:ring-blue-500">
                <div>
                    <span class="font-bold text-gray-700">{ship['dateFrom']}</span> 
                    <span class="text-gray-400">→</span> 
                    <span class="font-bold text-gray-700">{ship['dateTo']}</span>
                    <div class="text-blue-600 font-semibold flex items-center gap-1 mt-0.5">
                        <span>🚢</span> {ship['transportName']}
                    </div>
                </div>
            </div>
            <div class="text-right">
                <span class="bg-gray-100 text-gray-600 text-xs font-medium px-2 py-1 rounded-sm">
                    Рейс: {ship['voyageNumber']}
                </span>
            </div>
        </label>
        """
        
    html += f"""
    </div>
    <!-- Скрытый инпут order_id, если он пришел в фильтрах, чтобы тоже улетел в POST -->
    <input type="hidden" name="order_id" value="{order_id if order_id else ''}">
    
    <!-- Финальная кнопка действия -->
    <div class="pt-2 border-t border-gray-100 flex justify-end">
        <button type="submit" 
                class="bg-blue-600 hover:bg-blue-700 active:scale-98 text-white px-5 py-2 rounded-lg font-semibold text-sm cursor-pointer transition shadow-md shadow-blue-600/20">
            ✅ Добавить в базу
        </button>
    </div>
    </form>
    """
    return html
    

@app.post("/api/counterparties/get-or-create", response_model=CounterpartyRead)
async def get_or_create_counterparty(
    data: CounterpartyCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # 1. Ищем по точному совпадению имени (игнорируя регистр) для конкретного юзера
    query = select(Counterparty).where(
        Counterparty.user_id == current_user.id,
        Counterparty.name.ilike(data.name.strip())
    )
    result = await db.execute(query)
    existing = result.scalars().first()

    if existing:
        return existing

    # 2. Если не нашли — создаем нового
    new_party = Counterparty(
        user_id=current_user.id,
        name=data.name.strip(),
        inn=data.inn,
        address=data.address,
        contact_info=data.contact_info
    )
    db.add(new_party)
    await db.commit()
    await db.refresh(new_party)
    return new_party


async def sync_counterparty(db, user_id, name, inn, address, contact, is_carrier=False):
    if not name or not name.strip(): return None
    
    name = name.strip()
    # Ищем существующего
    query = select(Counterparty).where(Counterparty.user_id == user_id, Counterparty.name.ilike(name))
    res = await db.execute(query)
    cp = res.scalars().first()

    if cp:
        # Обновляем данные, если клиент их подправил в форме
        cp.inn = inn
        cp.address = address
        cp.contact_info = contact
        cp.is_carrier = is_carrier
        cp.use_count += 1
    else:
        # Создаем нового
        cp = Counterparty(user_id=user_id, name=name, inn=inn, address=address, contact_info=contact, is_carrier=is_carrier)
        db.add(cp)
    
    await db.flush()
    return cp.id

@app.get("/api/counterparties/search") #, response_model=list[CounterpartyRead])
async def search_counterparties(
    request: Request, #q: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    search_query = next(iter(request.query_params.values()), "")

    if not search_query:
        return HTMLResponse("empty")
    
    result = await db.execute(
        select(Counterparty)
        .where(
            Counterparty.user_id == current_user.id,
            Counterparty.name.ilike(f"%{search_query}%")
        ).limit(5)
    )
    
    cps = result.scalars().all()
    options = "".join([f'<option value="{cp.name}">' for cp in cps])
    return HTMLResponse(content=options)


@app.get("/api/search/address", dependencies=[Depends(get_current_user)])
async def search_address(request: Request):
    #query = request.query_params.get("q", "").strip()
    #query = request.query_params.get("pre_carriage_address", "").strip()
    query = next(iter(request.query_params.values()), "").strip()
    if not query or len(query) < 3:
        return HTMLResponse("")

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address",
            headers={"Authorization": f"Token {dadatoken}", "Content-Type": "application/json"},
            json={"query": query, "count": 5}
        )
        suggestions = resp.json().get("suggestions", []) if resp.status_code == 200 else []

    # Возвращаем простой список подсказок
    html = '<div class="absolute z-50 w-full bg-white border shadow-xl rounded-md mt-1">'
    for s in suggestions:
        html += f'''
        <div class="p-2 hover:bg-blue-50 cursor-pointer border-b text-sm"
             hx-on:click="this.closest('.address-group').querySelector('input').value = '{s['value']}'; this.parentElement.remove();">
            {s['value']}
        </div>
        '''
    html += '</div>'
    return HTMLResponse(html)

@app.get("/api/search/counterparty")
async def search_cp(request: Request, is_carrier: Optional[bool] = False, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    search_query = next(iter(request.query_params.values()), "").strip()
    
    # 1. Ищем своих в БД
    query = select(Counterparty).where(Counterparty.user_id == current_user.id)
    if is_carrier:
        query = query.where(Counterparty.is_carrier == True)

    if search_query:
        query = query.where(Counterparty.name.ilike(f"%{search_query}%"))
        query = query.order_by(Counterparty.use_count.desc())
    else:
        query = query.order_by(Counterparty.use_count.desc(), Counterparty.last_use.desc())
    
    db_result = await db.execute(query.limit(5))
    local_cps = db_result.scalars().all()

    # 2. Ищем внешних в DaData (только если есть поисковый запрос)
    external_cps = []
    if search_query and len(search_query) > 2: # Не ищем по 1-2 буквам
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/party",
                    headers={
                        "Authorization": f"Token {dadatoken}",
                        "Content-Type": "application/json"
                    },
                    json={"query": search_query, "count": 3}
                )
                if response.status_code == 200:
                    suggestions = response.json().get("suggestions", [])
                    # Форматируем под твою модель, чтобы шаблону было удобно
                    print(f"Найдено в DaData: {len(suggestions)}") 
                    for s in suggestions:
                        external_cps.append({
                            "is_external": True, # Флаг, что это из сети
                            "name": s["value"],
                            "inn": s["data"]["inn"],
                            "address": s["data"]["address"]["value"],
                            "raw_data": s["data"] # Для hx-on
                        })
        except Exception as e:
            print(f"DaData error: {e}")

    return templates.TemplateResponse(
        request=request,
        name = "partials/cp_search_results.html",
        context={"cps": local_cps, "external_cps": external_cps, "is_carrier": is_carrier}
    )


# Вспомогательная функция для "умного" поиска/создания
async def get_or_create_counterparty(name: str, user_id: int, db: AsyncSession, is_carrier: bool = False,  inn: Optional[str] = None, address: Optional[str] = None):
    if not name or not name.strip():
        return None
    name = name.strip()
    # Ищем существующего
    result = await db.execute(
        select(Counterparty).where(
            Counterparty.user_id == user_id,
            Counterparty.name.ilike(name)
        )
    )
    cp = result.scalars().first()
    if cp:
        # Если нашли — обновляем статистику использования
        cp.use_count += 1
        cp.last_use = datetime.utcnow()
        # Если старый контрагент теперь используется как перевозчик — дописываем ему флаг
        if is_carrier and not cp.is_carrier:
            cp.is_carrier = True
    else:
        # Создаем абсолютно нового контрагента со всей статистикой
        cp = Counterparty(
            name=name, 
            user_id=user_id,
            is_carrier=is_carrier,
            inn=inn,
            address=address,
            use_count=1,
            last_use=datetime.utcnow()
        )
        db.add(cp)
        
    await db.flush() # Выплескиваем в БД, чтобы зафиксировать изменения и получить ID
    return cp.id


@app.post("/api/orders")
async def start_order(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="partials/step_0_rules.html",
        context={}
    )

@app.post("/api/orders/init")
async def init_order(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    form_data = await request.form()
    
    # Шаг 0: Юридическая проверка
    if form_data.get("restricted_items") != "no":
        return HTMLResponse("Перевозка запрещена", status_code=403)

    # Создаем пустой черновик заявки
    new_order = CargoOrder(owner_id=current_user.id, status="draft", transport_type="CONTAINER")
    db.add(new_order)
    await db.commit()
    await db.refresh(new_order)
    
    # Справочники для Шага 1
    ports_res = await db.execute(select(Port).where(Port.is_active == True).order_by(Port.name))
    ports = ports_res.scalars().all()
    
    eq_res = await db.execute(select(Equipment).order_by(Equipment.name))
    equipments = eq_res.scalars().all()
    
    today = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    return templates.TemplateResponse(
        request=request,
        name="partials/step_1_route_and_equipment.html",
        context={
            "order_id": new_order.id, 
            "order": new_order, 
            "ports": ports,
            "equipments": equipments,
            "today": today, 
            "default_date": tomorrow, 
            "current_step": "step-1"
        }
    )

@app.get("/api/orders/{order_id}/step-1")
async def get_step_1(
    order_id: int, 
    request: Request, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    result = await db.execute(
        select(CargoOrder).where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    if not order: 
        raise HTTPException(status_code=404)

    ports_res = await db.execute(select(Port).where(Port.is_active == True).order_by(Port.name))
    ports = ports_res.scalars().all()
    
    eq_res = await db.execute(select(Equipment).order_by(Equipment.name))
    equipments = eq_res.scalars().all()

    today = date.today().isoformat()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()

    return templates.TemplateResponse(
        request=request,
        name="partials/step_1_route_and_equipment.html",
        context={
            "order": order, 
            "order_id": order_id, 
            "ports": ports, 
            "equipments": equipments,
            "today": today, 
            "default_date": tomorrow
        }
    )

@app.patch("/api/orders/{order_id}/step-1")
async def save_step_1(
    order_id: int,
    request: Request,
    pol_id: int = Form(...),
    pod_id: int = Form(...),
    loading_date: str = Form(...),
    equipment_id: int = Form(...),
    is_soc: bool = Form(False),
    needs_return: bool = Form(False),
    return_instructions: str = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    result = await db.execute(
        select(CargoOrder).where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    if not order:
        raise HTTPException(status_code=404)
    ensure_editable(order)

    # Записываем данные
    order.pol_id = pol_id
    order.pod_id = pod_id
    order.equipment_id = equipment_id
    order.is_soc = is_soc
    order.needs_return = needs_return if is_soc else False
    order.return_instructions = return_instructions if (is_soc and needs_return) else None
    
    if loading_date:
        order.loading_date = datetime.strptime(loading_date, "%Y-%m-%d").date()
        
    await db.commit()

    # Сразу подгружаем существующие контейнеры, если пользователь вернулся назад
    result = await db.execute(
        select(CargoOrder)
        .options(selectinload(CargoOrder.containers).selectinload(Container.items))
        .where(CargoOrder.id == order_id)
    )
    order = result.scalar_one()

    # Справочник оборудования для строк контейнеров внутри таблицы
    eq_res = await db.execute(select(Equipment))
    equipments = eq_res.scalars().all()

    return templates.TemplateResponse(
        request=request,
        name="partials/step_2_cargo_details.html",
        context={
            "order": order,
            "order_id": order_id,
            "equipments": equipments,
            "current_step": "step-2"
        }
    )

@app.get("/api/orders/{order_id}/step-2")
async def get_step_2(
    order_id: int, 
    request: Request, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    result = await db.execute(
        select(CargoOrder)
        .options(selectinload(CargoOrder.containers).selectinload(Container.items))
        .where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    if not order: 
        raise HTTPException(status_code=404)
    
    eq_res = await db.execute(select(Equipment))
    equipments = eq_res.scalars().all()

    return templates.TemplateResponse(
        request=request,
        name="partials/step_2_cargo_details.html",
        context={"order": order, "order_id": order_id, "equipments": equipments}
    )

@app.patch("/api/orders/{order_id}/step-2")
async def save_step_2(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    form_data = await request.form()
    
    result = await db.execute(
        select(CargoOrder)
        .options(selectinload(CargoOrder.containers))
        .where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    if not order:
        raise HTTPException(status_code=404)
    ensure_editable(order)

    # Удаляем старые контейнеры и сбрасываем кэш
    await db.execute(delete(Container).where(Container.order_id == order_id))
    await db.flush()

    # Твой парсинг динамических полей
    indices = form_data.getlist("row_idx[]")
    eq_ids = form_data.getlist("equipment_id[]")
    numbers = form_data.getlist("container_number[]")
    seals = form_data.getlist("seal[]")
    weights = form_data.getlist("weight_gross[]")
    pieces = form_data.getlist("pieces[]")
    description = form_data.getlist("cargo_description[]")
    is_lcl = form_data.getlist("is_lcl[]")
    
    vent_indices = form_data.getlist("ventilation[]")
    port_indices = form_data.getlist("port_plug[]")
    vessel_indices = form_data.getlist("vessel_plug[]")
    temps = form_data.getlist("temperature[]")
    plug_dates = form_data.getlist("plug_start_date[]")

    def get_val(lst, idx, default=None):
        return lst[idx] if idx < len(lst) else default

    for i, idx in enumerate(indices):
        new_con = Container(
            order_id=order_id,
            equipment_id=int(eq_ids[i]),
            is_soc=order.is_soc,
            is_lcl=idx in is_lcl,
            container_number=numbers[i] if i < len(numbers) else None,
            seal=seals[i] if i < len(seals) else None,
            weight_gross=float(get_val(weights, i)) if get_val(weights, i) else 0.0,
            pieces=int(get_val(pieces, i)) if get_val(pieces, i) else 0,
            cargo_description=get_val(description, i),
            temperature=float(temps[i]) if i < len(temps) and temps[i] else None,
            ventilation=idx in vent_indices,
            port_plug=idx in port_indices,
            vessel_plug=idx in vessel_indices,
        )

        date_str = plug_dates[i] if i < len(plug_dates) else None
        if date_str:
            try:
                new_con.plug_start_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError: pass

        # Парсинг вложенных CargoItems
        item_names = form_data.getlist(f"item_name[{idx}][]")
        item_weights = form_data.getlist(f"item_weight[{idx}][]")
        item_pieces = form_data.getlist(f"item_pieces[{idx}][]")

        for j in range(len(item_names)):
            if item_names[j].strip():
                new_item = CargoItem(
                    name=item_names[j],
                    weight_gross=float(item_weights[j]) if j < len(item_weights) and item_weights[j] else 0.0,
                    pieces=int(item_pieces[j]) if j < len(item_pieces) and item_pieces[j] else 0
                )
                new_con.items.append(new_item)

        db.add(new_con)

    await db.commit()

    # Перезагружаем заказ со связанными контрагентами для отображения на Шаге 3
    result = await db.execute(
        select(CargoOrder)
        .options(
            selectinload(CargoOrder.shipper),
            selectinload(CargoOrder.consignee),
            selectinload(CargoOrder.notify_party),
            selectinload(CargoOrder.pre_carriage_carrier),  # ЧИНИТ ТВОЮ ОШИБКУ ТУТ!
            selectinload(CargoOrder.pre_carriage_carrier),  # На всякий случай, если есть вывоз
            selectinload(CargoOrder.containers).selectinload(Container.items), # Чтобы контейнеры и их грузы тоже были в кэше
            selectinload(CargoOrder.containers).selectinload(Container.equipment),
            selectinload(CargoOrder.port_of_loading),  # Подгружаем порты для маршрута
            selectinload(CargoOrder.port_of_discharge)
        )
        .where(CargoOrder.id == order_id)
    )
    order = result.scalars().first()

    return templates.TemplateResponse(
        request=request,
        name="partials/step_3_parties_and_trucking.html",
        context={"order_id": order_id, "order": order, "current_step": "step-3"}
    )

@app.get("/api/orders/{order_id}/step-3")
async def get_step_3(
    order_id: int, 
    request: Request, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Загружаем заказ с контрагентами, чтобы поля формы заполнились, если пользователь вернулся назад
    result = await db.execute(
        select(CargoOrder)
        .options(
            selectinload(CargoOrder.shipper),
            selectinload(CargoOrder.consignee),
            selectinload(CargoOrder.notify_party),
            joinedload(CargoOrder.pre_carriage_carrier)
        )
        .where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    
    if not order: 
        raise HTTPException(status_code=404, detail="Заказ не найден")

    return templates.TemplateResponse(
        request=request,
        name="partials/step_3_parties_and_trucking.html",
        context={
            "order_id": order_id, 
            "order": order,
            "current_step": "step-3"
        }
    )


@app.patch("/api/orders/{order_id}/step-3")
async def save_step_3(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    form_data = await request.form()
    
    # Ищем заказ с проверкой владельца
    result = await db.execute(
        select(CargoOrder).where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = result.scalars().first()
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    ensure_editable(order)

    # --- СИНХРОНИЗАЦИЯ КОНТРАГЕНТОВ (Твои функции поиска/создания) ---
    order.shipper_id = await sync_counterparty(
        db, current_user.id, 
        form_data.get("shipper_name"), form_data.get("shipper_inn"), 
        form_data.get("shipper_address"), form_data.get("shipper_contact")
    )
    order.consignee_id = await sync_counterparty(
        db, current_user.id, 
        form_data.get("consignee_name"), form_data.get("consignee_inn"), 
        form_data.get("consignee_address"), form_data.get("consignee_contact")
    )
    order.pre_carriage_carrier_id = await sync_counterparty(
        db, current_user.id, 
        form_data.get("carrier_name"), form_data.get("carrier_inn"), 
        form_data.get("carrier_address"), form_data.get("carrier_contact"), is_carrier=True
    )
    
    notify_name = form_data.get("notify_name")
    order.notify_party_id = await get_or_create_counterparty(notify_name, current_user.id, db) if notify_name else None

    # --- НАЗЕМНОЕ ПЛЕЧО: ОТПРАВИТЕЛЬ (Pre-carriage / Экспорт) ---
    order.pre_carriage_required = "pre_carriage_required" in form_data
    if order.pre_carriage_required:
        # Наш вывоз: пишем адрес и контакт, затираем перевозчика клиента
        order.pre_carriage_address = form_data.get("pre_carriage_address")
        order.pre_carriage_contact = form_data.get("pre_carriage_contact")
        order.pre_carriage_carrier = None
    else:
        # Свой вывоз: затираем адрес и контакт, сохраняем ТК клиента
        order.pre_carriage_address = None
        order.pre_carriage_contact = None
        if "pre_carriage_carrier" in form_data:
            order.pre_carriage_carrier = form_data.get("pre_carriage_carrier")
    
    order.pre_carriage_date = parse_datetime(form_data.get("pre_carriage_date"))
    order.pre_carriage_comment = form_data.get("pre_carriage_comment")

    # --- НАЗЕМНОЕ ПЛЕЧО: ПОЛУЧАТЕЛЬ (On-carriage / Импорт) ---
    order.on_carriage_required = "on_carriage_required" in form_data
    if order.on_carriage_required:
        # Наш вывоз «до двери»: пишем адрес и контакт, затираем ТК на релиз
        order.on_carriage_address = form_data.get("on_carriage_address")
        order.on_carriage_contact = form_data.get("on_carriage_contact")
        order.on_carriage_notes = None
    else:
        # Свой вывоз из порта: затираем адрес и контакт, сохраняем ТК в notes
        order.on_carriage_address = None
        order.on_carriage_contact = None
        order.on_carriage_notes = form_data.get("on_carriage_notes") # Сюда пишется автоперевозчик
        
    order.on_carriage_date = parse_datetime(form_data.get("on_carriage_date"))
    order.on_carriage_comment = form_data.get("on_carriage_comment")

    # Меняем статус черновика, так как базовые шаги заполнены
    #order.status = "details_filled"
    
    # Фиксируем все изменения в PostgreSQL
    await db.commit()

    # --- ЗАГРУЗКА ДАННЫХ ДЛЯ ШАГА 4 (Сводная информация) ---
    # Делаем один мощный запрос, подтягивая вообще ВСЕ связи через joinedload/selectinload
    final_result = await db.execute(
        select(CargoOrder)
        .options(
            joinedload(CargoOrder.port_of_loading),
            joinedload(CargoOrder.port_of_discharge),
            joinedload(CargoOrder.shipper),
            joinedload(CargoOrder.consignee),
            joinedload(CargoOrder.notify_party),
            joinedload(CargoOrder.pre_carriage_carrier),
            selectinload(CargoOrder.containers).options(
                selectinload(Container.items),
                selectinload(Container.equipment),
                selectinload(Container.voyage).selectinload(Voyage.vessel)
            )
        )
        .where(CargoOrder.id == order_id)
    )
    full_order = final_result.scalars().first()

    # Отдаем Шаг 4 (order_summary.html)
    return templates.TemplateResponse(
        request=request,
        name="partials/order_summary.html", 
        context={
            "order_id": order_id, 
            "order": full_order, 
            "current_step": "step-4"
        }
    )

@app.get("/api/orders/{order_id}/step-4")
async def get_step_4(
    order_id: int, 
    request: Request, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # 1. Загружаем заказ со всей цепочкой связанных данных
    result = await db.execute(
        select(CargoOrder)
        .options(
            joinedload(CargoOrder.port_of_loading),
            joinedload(CargoOrder.port_of_discharge),
            joinedload(CargoOrder.shipper),
            joinedload(CargoOrder.consignee),
            joinedload(CargoOrder.notify_party),
            joinedload(CargoOrder.pre_carriage_carrier),
            # Вытягиваем контейнеры, а внутри них — грузы и типы оборудования
            selectinload(CargoOrder.containers).options(
                selectinload(Container.items),
                selectinload(Container.equipment),
                selectinload(Container.voyage).selectinload(Voyage.vessel)
            )
        )
        .where(
            CargoOrder.id == order_id, 
            CargoOrder.owner_id == current_user.id # Защита от чужих глаз
        )
    )
    order = result.scalars().first()
    
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")

    # 2. Отдаем шаблон сводной информации по заказу
    return templates.TemplateResponse(
        request=request,
        name="partials/order_summary.html", 
        context={
            "order_id": order_id, 
            "order": order,
            "current_step": "step-4"
        }
    )



@app.get("/api/orders/{order_id}/add-container-row")
async def add_container_row(request: Request, order_id: int, index: int = 0, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    # Теперь index берется из JS-параметра кнопки
    eq_res = await db.execute(select(Equipment))
    equipments = eq_res.scalars().all()
    order_res = await db.execute(
        select(CargoOrder).where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )
    order = order_res.scalars().first()
    if not order:
        raise HTTPException(status_code=404)

    return templates.TemplateResponse(
        request=request,
        name="partials/container_row.html", 
        context={
            "equipments": equipments, 
            "loop_index": index, # Передаем полученный индекс
            "container": None,
            "order": order
        }
    )



@app.get("/api/orders")
async def list_orders(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Загружаем заказы вместе со связанными портами для красоты
    result = await db.execute(
        select(CargoOrder)
        .options(
            joinedload(CargoOrder.port_of_loading),
            joinedload(CargoOrder.port_of_discharge),
            selectinload(CargoOrder.containers).joinedload(Container.equipment)
        )
        .where(
            CargoOrder.owner_id == current_user.id,
            CargoOrder.is_valid == True
        )
        .order_by(CargoOrder.id.desc())
    )
    orders = result.scalars().all()
    
    return templates.TemplateResponse(
        request=request,
        name="orders_list.html",
        context={"orders": orders}
    )



@app.post("/api/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # 1. Сначала помечаем невалидным сам заказ — только свой и ещё живой
    order_query = (
        update(CargoOrder)
        .where(
            CargoOrder.id == order_id,
            CargoOrder.owner_id == current_user.id,
            CargoOrder.is_valid == True
        )
        .values(is_valid=False)
    )
    result = await db.execute(order_query)
    if result.rowcount == 0:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Заказ не найден, уже отменен или у вас нет прав"
        )

    # Контейнер уже на терминале или в рейсе — отмена только через оператора
    locked = await db.execute(
        select(Container.id).where(
            Container.order_id == order_id,
            Container.is_cancelled.isnot(True),
            or_(Container.arrived_at.isnot(None), Container.voyage_id.isnot(None)),
        ).limit(1)
    )
    if locked.first():
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Контейнер уже принят на терминал — отменить заявку можно только через оператора"
        )

    # 2. Каскадно отменяем контейнеры заказа. Уже отменённые оператором не трогаем,
    #    чтобы не затереть его причину, дату и автора отмены.
    container_query = (
        update(Container)
        .where(Container.order_id == order_id, Container.is_cancelled.isnot(True))
        .values(
            is_cancelled=True,
            cancelled_by_id=current_user.id,
            cancelled_at=datetime.utcnow(),
            cancel_reason="Удален заказчиком"
        )
    )
    await db.execute(container_query)

    await db.commit()
    return HTMLResponse(status_code=200, content="")


@app.get("/api/orders/{order_id}/details")
async def get_order_details(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role not in [UserRole.ADMIN, UserRole.OPERATOR]:
        result = await db.execute(
            select(CargoOrder)
            .options(
                selectinload(CargoOrder.containers).selectinload(Container.equipment),
                selectinload(CargoOrder.containers).selectinload(Container.voyage).selectinload(Voyage.vessel),
                joinedload(CargoOrder.pre_carriage_carrier),
                joinedload(CargoOrder.shipper),
                joinedload(CargoOrder.consignee),
                joinedload(CargoOrder.notify_party)
            )
            .where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
        )
    else:
        result = await db.execute(
            select(CargoOrder)
            .options(
                selectinload(CargoOrder.containers).selectinload(Container.equipment),
                selectinload(CargoOrder.containers).selectinload(Container.voyage).selectinload(Voyage.vessel),
                joinedload(CargoOrder.pre_carriage_carrier),
                joinedload(CargoOrder.shipper),
                joinedload(CargoOrder.consignee),
                joinedload(CargoOrder.notify_party)
            )
            .where(CargoOrder.id == order_id) #, CargoOrder.owner_id == current_user.id)
        )
    order = result.scalars().first()
    

    # Возвращаем маленький паршиал со списком
    return templates.TemplateResponse(
        request=request,
        name="partials/order_details_table.html",
        context={"order": order}
    )

@app.get("/api/orders/{order_id}/summary")
async def get_order_summary(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    result = await db.execute(
        select(CargoOrder)
        .options(
            # Подгружаем всё дерево связей для финала
            selectinload(CargoOrder.containers).options(
                selectinload(Container.items),
                selectinload(Container.equipment),
                selectinload(Container.voyage).selectinload(Voyage.vessel)
            ),
            selectinload(CargoOrder.port_of_loading),
            selectinload(CargoOrder.port_of_discharge),
            selectinload(CargoOrder.shipper),
            selectinload(CargoOrder.consignee),
            #selectinload(CargoOrder.notify_party),       # ДОБАВЛЕНО: Уведомляемая сторона
            selectinload(CargoOrder.pre_carriage_carrier), # ДОБАВЛЕНО: Перевозчик на подачу (до вокзала/порта)
            #selectinload(CargoOrder.on_carriage_carrier),  # ДОБАВЛЕНО: Перевозчик на вывоз (после порта)
            selectinload(CargoOrder.equipment) # Общий тип из Шага 1
        )
        .where(CargoOrder.id == order_id)
    )
    order = result.scalars().first()

    # Клиент видит только свою заявку, оператор и админ — любую
    if not order or (current_user.role == UserRole.USER and order.owner_id != current_user.id):
        raise HTTPException(status_code=404, detail="Заказ не найден")

    return templates.TemplateResponse(
        request=request,
        name="partials/order_summary.html",
        context={"order": order, "order_id": order_id}
    )

@app.post("/api/orders/{order_id}/confirm")
async def confirm_order(
    order_id: int,
    request: Request,
    background_tasks: BackgroundTasks,      # Магия фонового выполнения FastAPI
    #email_to: str = Form(...),              # Прилетает из формы Шага 4
    #email_text: str = Form(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # Находим заказ
    #result = await db.execute(
    #    select(CargoOrder).where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    #)

    result = await db.execute(
        select(CargoOrder)
        .options(
            selectinload(CargoOrder.owner).joinedload(User.company),
            selectinload(CargoOrder.shipper),
            selectinload(CargoOrder.consignee),
            selectinload(CargoOrder.port_of_loading),
            selectinload(CargoOrder.port_of_discharge),
            selectinload(CargoOrder.equipment),
            selectinload(CargoOrder.containers).options(
                selectinload(Container.equipment),
                selectinload(Container.items)
            )
        )
        .where(CargoOrder.id == order_id, CargoOrder.owner_id == current_user.id)
    )

    order = result.scalars().first()

    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    ensure_editable(order)

    # Меняем статус
    order.status = "CONFIRMED"
    
    order.updated_at = datetime.now() 

    # Если пломбы указаны ещё в мастере — сразу сообщаем операторам, что контейнеры можно принимать
    sealed = [c for c in order.containers if c.seal and not c.is_cancelled]
    if sealed:
        await notify_staff(
            db, order,
            f"Клиент подтвердил заявку №{order.id} с указанными пломбами: "
            + ", ".join(f"{container_label(c)} — {c.seal}" for c in sealed)
            + ". Подтвердите поступление контейнеров на терминал."
        )

    # Здесь можно добавить логику уведомления оператора (email или Telegram)
    
    

    # 2. Генерируем байты PDF, используя твою логику
    #html_content = templates.get_template("pdf/booking_note.html").render({"order": order})
    
    #pdf_buffer = BytesIO()
    #pisa_status = pisa.CreatePDF(BytesIO(html_content.encode("utf-8")), dest=pdf_buffer)

    #if pisa_status.err:
    #    raise HTTPException(status_code=500, detail="Ошибка конвертации HTML в PDF")
        
    #pdf_bytes = pdf_buffer.getvalue()

    await db.commit()

     # 3. Отправляем тяжелую задачу с SMTP в фон, чтобы бэкенд мгновенно освободился
    #background_tasks.add_task(
    #    send_email_worker,
    #    to_email='auto@n-l-n.ru',
    #    order_id=order_id,
    #   pdf_bytes=pdf_bytes,
    #   text_body='сгенерированная заявка'
    #

    # После подтверждения возвращаем пользователя в список заказов (Dashboard)
    # Используем HTMX-заголовок для перенаправления или просто отдаем список
    return templates.TemplateResponse(
        request=request,
        name="partials/order_success.html", # Финальное "Спасибо!"
        context={"order": order, "order_id": order_id}
    )



@app.patch("/api/orders/containers/{container_id}/update-seal")
async def update_seal(
    container_id: int, 
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    form_data = await request.form()
    new_seal = form_data.get("seal")

    # Ищем контейнер и проверяем, что заказ принадлежит пользователю
    result = await db.execute(
        select(Container).join(CargoOrder).options(joinedload(Container.order)).where(
            Container.id == container_id,
            CargoOrder.owner_id == current_user.id
        )
    )
    container = result.scalars().first()
    
    if not container:
        raise HTTPException(status_code=404)

    # Статус заказа на DRAFT не проверяем: пломбу можно вносить до поступления на терминал.
    # После подтверждения поступления (или постановки в рейс) пломбу правит только оператор.
    if container.arrived_at or container.voyage_id or container.is_cancelled:
        raise HTTPException(status_code=409, detail="Контейнер уже принят на терминал — пломбу меняет оператор")

    old_seal = container.seal
    container.seal = new_seal.strip().upper() if new_seal and new_seal.strip() else None

    # Оператору — уведомление, что пломба указана и контейнер пора принимать.
    # По черновику не шлём: оператор узнает о пломбах при подтверждении заявки.
    order = container.order
    if container.seal and container.seal != old_seal and order.is_valid and order.status != "draft":
        await notify_staff_about_seal(db, container, order)

    await db.commit()
    
    # Возвращаем "Ок" или просто обновленное значение, чтобы HTMX успокоился
    return Response(status_code=200)

@app.get("/api/operator/orders/{order_id}/manage", dependencies=[Depends(require_staff)])
async def manage_order(order_id: int, request: Request, db: AsyncSession = Depends(get_db)):
    # Загружаем всё, включая данные по автодоставке и перевозчикам
    result = await db.execute(
        select(CargoOrder)
        .options(
            joinedload(CargoOrder.port_of_loading),
            joinedload(CargoOrder.port_of_discharge),
            joinedload(CargoOrder.pre_carriage_carrier),
            joinedload(CargoOrder.shipper),
            joinedload(CargoOrder.consignee),
            joinedload(CargoOrder.notify_party),
            selectinload(CargoOrder.containers).options(joinedload(Container.equipment))
        )
        .where(CargoOrder.id == order_id)
    )
    order = result.scalars().first()
    
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден.")
    
    return templates.TemplateResponse(
        request=request,
        name="operator/manage_order.html",
        context={"order": order, "user": getattr(request.state, "user", None)}
    )

@app.post("/api/operator/orders/{order_id}/update-ops", dependencies=[Depends(require_staff)])
async def update_order_ops(
    order_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    form_data = await request.form()
    ids = form_data.getlist("container_id[]")
    numbers = form_data.getlist("container_number[]")
    pins = form_data.getlist("pin_code[]")
    action = form_data.get("action") # save или confirm

    for i in range(len(ids)):
        con_id = int(ids[i])
        # Ищем конкретный контейнер
        result = await db.execute(
            select(Container).where(Container.id == con_id, Container.order_id == order_id)
        )
        container = result.scalar_one_or_none()
        if container is None:
            raise HTTPException(status_code=404, detail="Контейнер не найден в этой заявке")
        
        # Обновляем только если это COC (номера и пины) отключил пока
        #if not container.is_soc:
        #    # Номера могут приходить в меньшем количестве, если часть полей была readonly
            # Но мы используем скрытые поля или фиксированные индексы
        #    if i < len(numbers):
        #        container.container_number = numbers[i]
        #        container.valid_number = validate_container_number(numbers[i])

        #    if i < len(pins): container.pin_code = pins[i]
        
        # Обновляем

        if i < len(numbers):
            container.container_number = numbers[i]  # valid_number выставит модель

        if i < len(pins): container.pin_code = pins[i]

    # Если нажата кнопка "Подтвердить и запустить"
    if action == "confirm":
        result = await db.execute(select(CargoOrder).where(CargoOrder.id == order_id))
        order = result.scalar_one()
        # Уведомляем клиента один раз — при первом утверждении, а не при каждом пересохранении
        if order.status not in (STATUS_IN_PROGRESS, STATUS_EXECUTING):
            notify_owner(db, order, f"Ваша заявка №{order.id} утверждена оператором и принята в работу.")
            order.status = STATUS_IN_PROGRESS
        # Если все контейнеры уже распланированы по рейсам — сразу «Выполняется»
        await sync_order_status(db, [order.id])

    await db.commit()
    
    # Редирект обратно в дашборд оператора
    #return Response(headers={"HX-Redirect": "/api/operator/dashboard"})
    #return await operator_dashboard(request, db)
    return RedirectResponse(url="/admin/dashboard", status_code=303)


@app.patch("/api/operator/containers/{container_id}/cancel")
async def cancel_container(
    container_id: int, 
    request: Request,
    reason: str = Form(None), # Получаем из hx-include
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_staff)
):
    res = await db.execute(select(Container).where(Container.id == container_id))
    con = res.scalars().first()
    
    if con:
        con.is_cancelled = True
        con.cancel_reason = reason
        con.cancelled_at = datetime.now()
        con.cancelled_by_id = current_user.id
        await sync_order_status(db, [con.order_id])
        await db.commit()
    
    # Перерисовываем всю страницу, как и раньше
    return await manage_order(request=request, order_id=con.order_id, db=db)


@app.get("/api/operator/containers/{container_id}/cancel-form", dependencies=[Depends(require_staff)])
async def get_cancel_form(container_id: int):
    return HTMLResponse(content=f"""
        <div class="flex flex-col gap-1">
            <input type="text" name="reason" id="reason-{container_id}" 
                   placeholder="Причина..." 
                   class="text-[10px] border border-red-300 rounded p-1 w-32 focus:outline-none">
            <div class="flex gap-2 justify-center">
                <button hx-patch="/api/operator/containers/{container_id}/cancel"
                        hx-include="#reason-{container_id}"
                        hx-target="#main-content"
                        class="text-[10px] bg-red-600 text-white px-2 py-0.5 rounded">OK</button>
                <button hx-get="/api/operator/dashboard" hx-target="#main-content" 
                        class="text-[10px] text-gray-500">Отмена</button>
            </div>
        </div>
    """)


@app.get("/api/orders/{order_id}/pdf")
async def generate_pdf(
    order_id: int, 
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # 1. Загружаем данные (как для Summary)
    result = await db.execute(
        select(CargoOrder)
        .options(
            selectinload(CargoOrder.owner).joinedload(User.company), # Данные вашей компании
            selectinload(CargoOrder.shipper),
            selectinload(CargoOrder.consignee),
            selectinload(CargoOrder.pre_carriage_carrier),
            selectinload(CargoOrder.port_of_loading),
            selectinload(CargoOrder.port_of_discharge),
            selectinload(CargoOrder.equipment),
            selectinload(CargoOrder.containers).options(
                selectinload(Container.equipment),
                selectinload(Container.items)  # Те самые CargoItems
            )
        )
        .where(CargoOrder.id == order_id)
    )
    order = result.scalars().first()

    # Клиент скачивает только свою заявку, оператор и админ — любую
    if not order or (current_user.role == UserRole.USER and order.owner_id != current_user.id):
        raise HTTPException(status_code=404, detail="Заказ не найден")

    # 2. Рендерим HTML через Jinja
    html_content = templates.get_template("pdf/booking_note.html").render({"order": order})

    # 3. Конвертируем HTML в PDF
    pdf_buffer = BytesIO()
    pisa_status = pisa.CreatePDF(BytesIO(html_content.encode("utf-8")), dest=pdf_buffer)

    if pisa_status.err:
        return Response(content="Ошибка генерации PDF", status_code=500)

    # 4. Отдаем файл браузеру
    pdf_buffer.seek(0)
    return Response(
        content=pdf_buffer.getvalue(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=Booking_Note_{order_id}.pdf"
        }
    )

def build_pdf_bytes(order, template_env) -> bytes:
    """Принимает объект заказа и Jinja-окружение, возвращает чистые байты PDF"""
    # Твой оригинальный рендеринг и кодирование в utf-8
    html_content = template_env.get_template("pdf/booking_note.html").render({"order": order})
    
    pdf_buffer = BytesIO()
    pisa_status = pisa.CreatePDF(BytesIO(html_content.encode("utf-8")), dest=pdf_buffer)

    if pisa_status.err:
        raise HTTPException(status_code=500, detail="Ошибка конвертации HTML в PDF")
        
    return pdf_buffer.getvalue()

def send_email_worker(to_email: str, order_id: int, pdf_bytes: bytes, text_body: str):
    """Этот воркер теперь полностью изолирован от БД и не вызовет MissingGreenlet"""
    msg = MIMEMultipart()
    msg["From"] = SMTP_USER
    msg["To"] = to_email
    msg["Subject"] = f"Заявка на контейнерную перевозку №{order_id}"

    msg.attach(MIMEText(text_body, "plain", "utf-8"))

    part = MIMEBase("application", "octet-stream")
    part.set_payload(pdf_bytes) # Просто вставляем готовые байты из памяти
    encoders.encode_base64(part)
    part.add_header(
        "Content-Disposition",
        f"attachment; filename=Booking_Note_{order_id}.pdf",
    )
    msg.attach(part)


    try:
        # 1. Подключаемся к 25 порту в режиме чистого текста
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15.0) as server:
            server.ehlo()  # Приветствуем сервер
            
            # 2. Передаем логин и пароль (авторизация без TLS)
            server.login(SMTP_USER, SMTP_PASSWORD)
            
            # 3. Отправляем письмо
            server.sendmail(SMTP_USER, to_email, msg.as_string())
            print(f" Mail successfully sent with AUTH to {to_email}")
            
    except Exception as e:
        print(f"❌ Corporate SMTP Auth Error: {e}")