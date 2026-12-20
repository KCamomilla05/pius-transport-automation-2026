"""Воспроизведение учебного расчёта 3.2–3.3. Стандартная библиотека Python 3.10+."""
from math import ceil, isclose
import json

# Часы работы подрядчика по последовательно принимаемым пакетам.
# Код, содержание, вариант А, добавка В, изменение В при разработке с ИИ.
WORK = [
    ('T001', 'Правила, обследование и спецификация', 96, 24, 8),
    ('T002–003', 'Данные, импорт, смены, черновик', 240, 0, -32),
    ('T004', 'Решатель, шаблон отчёта, резерв и агент', 192, 144, -24),
    ('T005', 'Независимый контроль и утверждение', 120, 24, 0),
    ('T006–008', 'Исполнение, отклонения, документы', 312, 0, -40),
    ('T009–010', 'Сверка, ремонт, ГСМ, отчёты', 240, 0, -32),
    ('T011', 'Доступ, нагрузка, отказы и испытания', 144, 48, 24),
    ('T012', 'Перенос, обучение, поддержка пилота', 96, 24, 0),
]
RATE = 1500  # руб./ч подрядчика
STAFF = 600  # руб./ч внутреннего ресурса
CAPACITY = 3 * 24  # продуктивные чел.-ч в неделю
PILOT = 20 // 5  # минимальная длительность T012
SETUP = (120000, 60000)  # приобретение и настройка оборудования
INTERNAL = (80, 40)  # внутренний труд при внедрении
SUPPORT = (12, 4)  # часы подрядчика в месяц
PLATFORM = (6000, 1000)  # руб./мес. инфраструктуры
CONTROL = (2, 4)  # чел.-ч/мес. на контроль качества вне обработки заказов
AI_TOOLS = 36000  # отдельное допущение по инструментам разработки
R = 0.10
YEARS = 3
DAYS = 240
PACKS = 1

def schedule(j):
    hours = [sum(row[2:3+j]) for row in WORK]
    weeks = [max(ceil(h / CAPACITY), PILOT if i == len(hours)-1 else 1)
             for i, h in enumerate(hours)]
    return dict(hours=hours, weeks=weeks, total=sum(hours), duration=sum(weeks))

def factor(rate=R, years=YEARS):
    return sum((1+rate)**(-i) for i in range(1, years+1))

def cost(j):
    scenario = schedule(j)
    def component(x):
        return sum(x[:1+min(j,1)])
    investment = scenario['total']*RATE+component(SETUP)+(AI_TOOLS if j==2 else 0)
    yearly = (component(SUPPORT)*RATE + component(PLATFORM))*12
    cash = investment + yearly*YEARS
    hours = component(INTERNAL) + component(CONTROL)*12*YEARS
    pv = factor()
    delay = (1+R)**(-scenario['duration']/52)
    return dict(**scenario, investment=investment, annual=yearly, tco=cash,
                internal_hours=hours, resource_tco=cash+hours*STAFF,
                operating_per_pack=yearly/(DAYS*PACKS),
                full_per_pack=cash/(DAYS*PACKS*YEARS),
                npv_no_benefit=-investment-yearly*pv,
                threshold=yearly+investment/pv,
                delayed_npv=-investment-yearly*pv*delay,
                delayed_threshold=yearly+investment/(pv*delay))

def results():
    a,v,dev = map(cost,range(3))
    extra = {k:v[k]-a[k] for k in a if k not in ('hours','weeks','delayed_threshold')}
    assert extra['investment']==sum(r[3] for r in WORK)*RATE+SETUP[1]
    assert isclose(extra['threshold'],extra['annual']+extra['investment']/factor())
    assert isclose(dev['tco']-v['tco'],sum(r[4] for r in WORK)*RATE+AI_TOOLS)
    assert factor(0)==YEARS
    sensitivity = [{'rate':rate, 'years':years, 'a':a['annual']+a['investment']/factor(rate,years),
                    'agent':extra['annual']+extra['investment']/factor(rate,years)}
                   for rate,years in [(0,3),(.1,3),(.2,3),(.1,1),(.1,5)]]
    return dict(automation=a, hybrid=v, increment=extra, assisted_development=dev,
                sensitivity=sensitivity)

if __name__ == '__main__':
    print(json.dumps(results(),ensure_ascii=False,indent=2))
