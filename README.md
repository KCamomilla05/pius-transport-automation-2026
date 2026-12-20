# ИУС транспортного отдела компании оптовой торговли

Индивидуальный кейс-проект · НИУ ВШЭ · Системный анализ и математические технологии

Редакция от 20.12.2026. Проект готовится к общей итоговой сдаче. Целевые показатели приёмки, макеты и результаты испытаний приведены раздельно.

**Отчёты Word** · [Этап 1. Процессы и требования](01-stage-transport/report/Dzhakhangirova-transport-stage1.docx) · [Этап 2. Архитектура и прототип](02-stage-architecture/report/Dzhakhangirova-transport-stage2.docx) · [Этап 3. ТЭО](03-stage-feasibility/report/Dzhakhangirova-transport-stage3.docx)

**Этап 3 подготовлен к защите.** [Состав ТЭО и воспроизведение](03-stage-feasibility/README.md) · [Модель Excel](03-stage-feasibility/03-economic-inputs.xlsx). При условных расходах за три года базовой ИУС нужно покрыть около 1,205 млн руб. в год. Включение агента требует ещё около 267 тыс. руб. в год. Это пороги безубыточности. Фактический эффект требует пилота.

**Этап 2 готов к рассмотрению.** [Сценарий защиты и границы выводов](02-stage-architecture/08-stage2-review.md) · [Разметка для проверки](02-stage-architecture/experiments/2.6/reference/ai02_reference_100.xlsx) · [Сравнение с Qwen в Excel](02-stage-architecture/experiments/2.6/output/2.6.2/ai02_qwen_100.xlsx) · [Протокол на 100 заявках](02-stage-architecture/experiments/2.6/2.6.2-results.md)

В серии 2.6.2 у Qwen с проверкой 72 точных разбора из 100, у правил без модели — 93. В трёх случаях только Qwen верно распознала необходимость уточнить время. Полнота гибрида 71,9 % при целевом значении 95 %. Результат предварительный. Для показа в окне достаточно выбрать «2 заявки».

**С чего начать** — [состояние MVP и команды для Windows](02-stage-architecture/prototype-harness/README.md) · [демо P1 в Tkinter](02-stage-architecture/prototype-harness/run-demo.cmd) · [протокол 2.5](02-stage-architecture/experiments/2.5-results.md) · [исходные Excel](02-stage-architecture/experiments/2.5-inputs/) · [решения по версиям в 2.4](02-stage-architecture/experiments/2.4-p1.md) · [результат контрольного расчёта](02-stage-architecture/prototype-harness/mcp_servers/README.md) · [последовательность P1](02-stage-architecture/architecture/p1-sequence.png)

**Для демонстрации AI-02** — [порядок показа и устройство агента](02-stage-architecture/experiments/2.6/README.md) · [100 исходных заявок](02-stage-architecture/experiments/2.6/input/) · [две заявки для Tkinter](02-stage-architecture/experiments/2.6/demo/) · [выходной Excel по архиву 2.5](02-stage-architecture/experiments/2.6/output/2.5/qwen_analysis_2.5.xlsx)

## Задача

Отдел планирует забор товара у поставщиков и доставку клиентам силами собственного парка и сторонних ТК. План проверяется отдельно по автомобилю и водителю за рабочий день. При выборе внешней перевозки используются согласованные условия известного рейса. Решение по проверенной версии принимает менеджер по планированию.

| Раздел | Что изучить | Состояние |
|---|---|---|
| Исходные данные | [Задание](Требования.txt) · [Кейс](кейс.txt) | Сохранены без изменений |
| 1. Процессы и требования | [Указатель этапа](01-stage-transport/README.md) · [Спецификация](01-stage-transport/specs/001-transport/spec.md) · [План](01-stage-transport/specs/001-transport/plan.md) · [Задачи](01-stage-transport/specs/001-transport/tasks.md) | Уточнены AI-02, AI-04, AI-06 и SDD на основе c365c93. [Word](01-stage-transport/report/Dzhakhangirova-transport-stage1.docx) · [PDF](01-stage-transport/report/Dzhakhangirova-transport-stage1.pdf) |
| 2. Архитектура | [Три представления](02-stage-architecture/architecture/01-architecture-overview.md) · [Макеты](02-stage-architecture/ui-mockups/02-ui-and-human-gates.md) · [MCP и harness](02-stage-architecture/mcp-servers/03-mcp-and-harness.md) · [Сравнение](02-stage-architecture/04-architecture-comparison.md) · [Угрозы](02-stage-architecture/05-security-threat-model.md) · [Задача оптимизации](02-stage-architecture/architecture/06-routing-model.md) | Комплект 2.6.2 подготовлен. Разметка и выводы ожидают проверки автором. В P1 проверены импорт, Qwen, расчёт через MCP, М2, отчёт AI-04, решение менеджера и резерв М1. |
| 3. ТЭО | [Метод оценки](03-stage-feasibility/01-method.md) · [Допущения](03-stage-feasibility/02-assumptions.md) · [Сроки, TCO и сценарии](03-stage-feasibility/04-economics.md) · [Эксплуатация и риски](03-stage-feasibility/05-operations-risks.md) | Подготовлена редакция 1.0. Учебная смета и измеренные результаты разделены. HG-3 открыт. |

## Как связаны части работы

Согласованы направления изменений ИЗМ-01–31. [Конституция 1.2.0](01-stage-transport/.specify/memory/constitution.md) определяет ответственность и контроль. [Матрица](01-stage-transport/06-traceability-matrix.md) связывает EARS, процессы, архитектуру и критерии приёмки. ИЗМ-01–09 отражены в требованиях, ИЗМ-10–16 — в архитектуре. ИЗМ-17–22 относятся к имеющемуся расчётному компоненту. ИЗМ-23–25 реализованы в локальном MVP 2.3 после согласования контракта AI-02/1.3. В 2.4 реализованы ИЗМ-26–28. В 2.5 по ИЗМ-29–31 проверены резерв М1, журнал отказов и парное сравнение с участником. Объём реализации и ограничения приведены в [описании стенда](02-stage-architecture/prototype-harness/README.md).

В [запусках 2.3](02-stage-architecture/experiments/2.3-p1.md) сопоставлены ручной и гибридный режимы с одинаковыми учебными уточнениями. Ввод решений по строкам автоматизирован только для опыта. Из 15 строк одна требует уточнения адреса, семь назначены ранее, шесть распределены решателем, одна превышает грузоподъёмность. Сведения о рейсах и тарифах синтетические. Демонстрация не доказывает сокращение трудозатрат, достижение AI-02 или экономический эффект AI-07.

## Локальная проверка Qwen2.5 3B

[Протокол опыта 2.2](02-stage-architecture/experiments/2.2-qwen.md) · [Исходные ответы и время запросов](02-stage-architecture/experiments/2.2-qwen.json)

На компьютере проекта установлены Ollama 0.40.24 и Qwen2.5 3B. В отдельном опыте правильно разобраны три из пяти непустых комментариев. Ошибки повторились при смене порядка строк. Пустой контроль дал вымышленное условие. Результаты относятся к модели без доступа к инструментам. На момент опыта 2.2 приложение ещё не было подключено.

[Повторный опыт 2.2.1](02-stage-architecture/experiments/2.2.1-qwen.md) · [Контракт AI-02/1.3](02-stage-architecture/mcp-servers/03-mcp-and-harness.md#контракт-извлечения-ai-02) · [Данные](02-stage-architecture/experiments/2.2.1-qwen.json)

В каждой повторной серии полностью верны 4 из 5 непустых строк, медиана времени пяти запросов — 28,99 с. Пустые строки теперь исключены до запроса. В первой попытке после загрузки пропущен гидроборт, при повторах изменена цитата температуры. Независимая приёмка AI-02 впереди.

## Итоги проверки 2.5

[Измерения и выводы](02-stage-architecture/experiments/2.5-results.md) · [Реестр снабжения](02-stage-architecture/experiments/2.5-inputs/supply_orders.xlsx) · [Реестр сбыта](02-stage-architecture/experiments/2.5-inputs/sales_orders.xlsx) · [Парк и матрица](02-stage-architecture/experiments/2.5-inputs/fleet_and_matrix.json) · [Журналы и отчёты](02-stage-architecture/experiments/2.5-evidence/)

На фиксированных уточнениях ручной и гибридный варианты дали одинаковые назначения. Программа с Qwen затратила дополнительно 23,560 с по медиане трёх пар. В двух парах с совпавшими результатами участника активное время выросло. Снижение трудозатрат не подтверждено. Резерв М1 сохранил 13 назначений, стоимость дня на учебных данных выросла с 16 400 до 16 960 руб. В шести сценариях отказов проверено 274 из 274 ожидаемых событий. Это локальные испытания P1.

## Подготовка к итоговой защите

1. Проверить [предварительную разметку и выводы](02-stage-architecture/experiments/2.6/README.md). Рассмотреть [сверку с заданием этапа 2](02-stage-architecture/architecture/01-architecture-overview.md#5-сверка-с-заданием-второго-этапа) и воспроизвести P1 по [сценарию защиты](02-stage-architecture/prototype-harness/README.md#2-сценарий-защиты). HG-2.5 и защита HG-2 открыты.
2. Проверить [допущения и расчёт](03-stage-feasibility/README.md). Показать влияние одной минуты за пакет на труд и ЧДД. Объяснить, почему одинаковые маршруты при одинаковом вводе не доказывают экономию от агента.
3. Воспроизвести демонстрацию и сверить состав публикации. В приложении Б отчётов этапов 2 и 3 разобраны ошибки агента и их последствия. [Разбор ранних примеров](02-stage-architecture/07-ai-errors.md) также доступен [в PDF](02-stage-architecture/output/pdf/07-ai-errors.pdf). Итоговая защита HG-3 предстоит.

Журнал использования ИИ в учебной работе ведётся в [этапе 1](01-stage-transport/logs/agent-decisions-log.md), [записях 01–25](02-stage-architecture/ui-mockups/02-ui-and-human-gates.md#журнал-работы-ии-над-проектом), [записях 26–57](02-stage-architecture/mcp-servers/03-mcp-and-harness.md#журнал-работы-ии-над-проектом) и [записях 58–63](03-stage-feasibility/README.md#журнал-работы-ии-над-проектом). Операционный журнал каждого запуска сохраняется отдельно в `runs/run-…/audit_log.jsonl`. Промежуточные проверки преподавателя не отмечены пройденными. До публикации сохранить скрытый каталог `.specify` первого этапа, исключить локальную среду, закрытые данные и ключи.
