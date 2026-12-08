"""complex_scenario 模式代码生成。

提供复杂场景测试用例的代码生成函数：请求源获取、步骤函数名/体生成、
headers 差异对比、步骤断言等。

所有函数通过 ``render_ctx`` 字典接收 async_mode 相关的预计算常量，
避免依赖 TestCaseGenerator 实例。
"""

from __future__ import annotations

import os
import re
from typing import Any

from .codegen import render_lines
from .config import APIConfig
from .db_probe import extract_db_values
from .logger import logger
from .models import APIFileInfo, ParsedRequestInfo
from .step_values import (
    ScenarioValuePlan,
    StepValueContext,
    _path_segments,
    build_scenario_value_plan,
    collect_append_path,
    collect_file_field,
    find_collect_config,
    make_step_key,
    render_param_dict_code,
    render_test_data_init,
)
from .url_matcher import URLMatcher
from .utils import (
    extract_service_package,
    format_parameter_value,
    format_params_for_python,
    header_value_formatter,
    parse_api_file,
    sanitize_remark,
)

# ==================== 请求与信息提取 ====================

# id 类参数库探测未命中时的兜底值（服务端普遍对主键/外键做非空校验）
_ID_PARAM_FALLBACK = 1


def _is_id_param(name: str) -> bool:
    """参数名是否属于 id 类（主键/外键）：``id``、``xxx_id``、``xxxId``。

    驼峰后缀按大小写敏感匹配 ``Id``，避免 paid/valid/grid 等以 id 结尾的
    普通单词被误判。
    """
    lowered = name.lower()
    if lowered == "id" or lowered.endswith("_id"):
        return True
    return len(name) > 2 and name.endswith("Id")


def _fill_empty_id_params(payload: Any) -> None:
    """就地给 payload 中取不到值的 id 类参数补兜底值。

    id 类参数留空会被服务端非空校验拒绝（如「校验错误:文件素材ID不为空」
    直接返回 code 500），库探测未命中时统一兜底为首条主键。兜底只针对
    None 与空串，不影响其他空值参数（空容器等仍按原样输出）。
    """
    if not isinstance(payload, dict):
        return
    for key, value in payload.items():
        if not _is_id_param(key):
            continue
        # 保持声明类型形态：数值声明默认 None 给 int，字符串声明默认空串给 str
        if value is None:
            payload[key] = _ID_PARAM_FALLBACK
        elif value == "":
            payload[key] = str(_ID_PARAM_FALLBACK)


def _apply_db_example_values(api_info: APIFileInfo) -> tuple[dict[str, Any], Any]:
    """把 db_params 的示例值覆盖到模拟请求的 params/data（仅覆盖同名键）。

    无 HAR 时 complex_scenario 的传参来自 api.json 的类型默认值；若 api 生成
    阶段探测过数据库（api.json 含 db_params），这里用示例值覆盖同名参数，
    使场景用例拿到真实可用的传参（如写接口的主键 id）。只覆盖不改键集合：
    未匹配的 DB 字段不会作为新参数塞进请求。

    覆盖完成后对 id 类参数做一次空值兜底：库探测常常找不到 id 的真实来源表
    （日志型接口的 id 指向被关联实体表，自动找表只会命中日志表或因并列候选放弃），
    此时按 ``_ID_PARAM_FALLBACK`` 补值，避免生成的用例必然踩服务端非空校验。
    """
    db_values = extract_db_values(api_info.db_params)
    query_params = dict(api_info.params) if isinstance(api_info.params, dict) else api_info.params
    post_data = dict(api_info.data) if isinstance(api_info.data, dict) else api_info.data
    if db_values:
        if isinstance(query_params, dict):
            for key, value in db_values.items():
                if key in query_params:
                    query_params[key] = value
        if isinstance(post_data, dict):
            for key, value in db_values.items():
                if key in post_data:
                    post_data[key] = value
    _fill_empty_id_params(query_params)
    _fill_empty_id_params(post_data)
    return query_params, post_data


def get_requests_from_source(
    har_file_path: str | None,
    api_files: list[str],
    target_api_file: str | None,
    har_parser: Any = None,
    filter_duplicate_url: bool = False,
) -> list[ParsedRequestInfo]:
    """从 HAR 文件或 API 文件获取请求信息。

    优先从 HAR 文件获取，如果 HAR 文件不存在或为空，则从 API 文件构建请求信息。

    Args:
        har_file_path: HAR 文件路径
        api_files: API 文件路径列表
        target_api_file: 目标 API 文件路径
        har_parser: HARParser 实例（可选）
        filter_duplicate_url: 是否过滤重复 URL

    Returns:
        请求信息列表
    """
    if har_file_path and os.path.exists(har_file_path) and har_parser is not None:
        return har_parser.extract_requests_from_har(har_file_path, filter_duplicate_url)

    requests: list[ParsedRequestInfo] = []
    if not (target_api_file and os.path.exists(target_api_file)):
        return requests
    api_info = parse_api_file(target_api_file)
    if not api_info:
        return requests
    if not api_info.url:
        logger.error(
            f"API文件 {target_api_file} 元数据缺少 url 字段，跳过构建模拟请求"
        )
        return requests
    # 数据库示例值覆盖：无 HAR 时让模拟请求携带 db_params 的真实示例值
    query_params, post_data = _apply_db_example_values(api_info)
    requests.append(
        ParsedRequestInfo(
            url=api_info.url,
            method="GET",
            query_params=query_params,
            post_data=post_data,
            headers=api_info.headers,
        )
    )
    return requests


def extract_api_info_for_scenario(
    target_api_file: str | None,
    api_dir: str,
) -> tuple[str | None, str]:
    """从 API 文件提取接口信息（场景模式专用）。

    Args:
        target_api_file: 目标 API 文件路径
        api_dir: API 文件目录路径

    Returns:
        (feature_name, story_name) 元组
    """
    feature_name = ""
    story_name = ""

    if target_api_file:
        feature_name = extract_service_package(target_api_file, api_dir)
        if feature_name is None:
            feature_name = "TODO 未找到对应信息，请检查！"

        result = parse_api_file(target_api_file)
        api_url = result.url
        if api_url:
            story_name = api_url

    return feature_name, story_name


# ==================== 场景测试方法定义 ====================


def gen_scenario_test_method_definition(
    render_ctx: dict[str, Any],
    target_api_file: str,
) -> list[str]:
    """生成场景测试方法定义。

    Args:
        render_ctx: 模板渲染上下文
        target_api_file: 目标 API 文件路径

    Returns:
        测试方法定义代码行列表
    """
    api_info = parse_api_file(target_api_file)
    if not api_info.function_name:
        logger.error(f"API文件 {target_api_file} 缺少 function_name，无法生成步骤方法")
        return []
    api_description = api_info.description or api_info.function_name

    return render_lines(
        "s_test_method_definition.j2",
        title=sanitize_remark(api_description),
        def_prefix=render_ctx["def_prefix"],
        function_name=api_info.function_name,
    )


# ==================== 步骤函数生成 ====================


# 时间参数录制值的 strftime 形态推断（完整 datetime → 日期 → 年月，其余返回 None）
_DATETIME_FORMAT_PATTERNS = (
    (re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$"), "%Y-%m-%d %H:%M:%S"),
    (re.compile(r"^\d{4}-\d{2}-\d{2}$"), "%Y-%m-%d"),
    (re.compile(r"^\d{4}-\d{2}$"), "%Y-%m"),
)


def _infer_datetime_format(value: Any) -> str | None:
    """从录制值字符串形态推断 strftime 格式；非日期串（含数值时间戳）返回 None。"""
    if not isinstance(value, str):
        return None
    for pattern, fmt in _DATETIME_FORMAT_PATTERNS:
        if pattern.fullmatch(value):
            return fmt
    return None


def build_scenario_time_expressions(
    matched: list[tuple[str, APIFileInfo, ParsedRequestInfo]],
    plan: ScenarioValuePlan,
) -> dict[str, str]:
    """为用例级时间对参数生成 datetime 动态取值表达式。

    依据 api.json 的 time_pairs 元数据识别参数角色（start/end），以 HAR
    录制值的字符串形态推断 strftime 格式（保持请求形态不变）；仅当参数
    落在用例级 test_data（test_data 取值来源）且录制值形态可识别时生效：

    - start：当天零点；
    - end：明天零点。

    date 对象对时间指令（%H:%M:%S）恒输出 00:00:00，用 .date() 取值即可
    天然归零，省去 replace 归零链——与 list_query 产物的 datetime 内联
    形态同样简洁。

    Returns:
        参数名 → 表达式代码映射（有表达式时生成物需补充 datetime/timedelta 导入）
    """
    exprs: dict[str, str] = {}
    for _, api_info, request_info in matched:
        har_values: dict[str, Any] = dict(request_info.path_params or {})
        har_values.update(request_info.query_params or {})
        if isinstance(request_info.post_data, dict):
            har_values.update(request_info.post_data)
        for info in api_info.time_pairs.values():
            for role, key in (("start", info["start"]), ("end", info["end"])):
                if key in exprs or key not in plan.test_data_values:
                    continue
                fmt = _infer_datetime_format(har_values.get(key))
                if fmt is None:
                    continue
                if role == "start":
                    exprs[key] = f'datetime.now().date().strftime("{fmt}")'
                else:
                    exprs[key] = f'(datetime.now() + timedelta(days=1)).date().strftime("{fmt}")'
    return exprs


def _inject_time_imports(content: list[str]) -> None:
    """为动态取值表达式补充 datetime/timedelta 导入（幂等）。

    与 list_query 路径的 insert_datetime_import 同款定位（``import os`` 后
    插入）；已存在 ``from datetime import datetime`` 时原地扩展 timedelta。
    """
    if "from datetime import datetime, timedelta" in content:
        return
    if "from datetime import datetime" in content:
        idx = content.index("from datetime import datetime")
        content[idx] = "from datetime import datetime, timedelta"
        return
    os_idx = next((i for i, line in enumerate(content) if line == "import os"), 0)
    content.insert(os_idx + 1, "from datetime import datetime, timedelta")


# 新增类接口词元：编号唯一约束只对新建实体有意义，查询/编辑接口的编号
# 是已有实体标识，动态化会查不到数据或撞唯一校验
_CREATE_API_TOKENS = ("add", "create", "save", "insert")
# 编号类备注关键字：人工录入的唯一编号（如“活动编号”）；实体编码备注
# 为“编码”（如“主产品编码”），不命中，避免把响应引用的编码动态化
_NUMBER_REMARK_KEYWORD = "编号"
# 编号动态值的取值格式：运行日时间戳（秒级），14 位纯数字
_NUMBER_TIMESTAMP_FORMAT = "%Y%m%d%H%M%S"


def _is_create_api(api_info: APIFileInfo) -> bool:
    """接口是否为新增类（函数名词元以 add/create/save/insert 开头）。"""
    tokens = re.split(r"[^A-Za-z]+", api_info.function_name or "")
    return any(token.lower().startswith(_CREATE_API_TOKENS) for token in tokens if token)


def build_scenario_number_expressions(
    matched: list[tuple[str, APIFileInfo, ParsedRequestInfo]],
    plan: ScenarioValuePlan,
) -> dict[str, str]:
    """为新增类接口的“编号”参数生成时间戳动态取值表达式。

    服务端要求新建实体的编号全局唯一（如活动编号 activityNumber），录制
    值重复提交会撞唯一校验，故改为运行日时间戳。识别条件须同时满足：

    - 接口为新增类（函数名词元以 add/create/save/insert 开头）；
    - 参数备注含“编号”（实体编码类备注为“编码”，不命中）；
    - 录制值为纯数字串（≥4 位，排除 status/count 类短数字与字母编号）；
    - 参数名不含 id（id 是实体主键，不是录入编号）；
    - 参数落在用例级 test_data（未被前序响应引用——响应引用的编号是
      实体已有标识，不能改）。

    Returns:
        参数名 → 表达式代码映射（有表达式时生成物需补充 datetime 导入）
    """
    exprs: dict[str, str] = {}
    for _, api_info, request_info in matched:
        if not _is_create_api(api_info):
            continue
        har_values: dict[str, Any] = dict(request_info.path_params or {})
        har_values.update(request_info.query_params or {})
        if isinstance(request_info.post_data, dict):
            har_values.update(request_info.post_data)
        for name, value in har_values.items():
            if name in exprs or name not in plan.test_data_values:
                continue
            if "id" in name.lower():
                continue
            remark = str((api_info.param_remarks or {}).get(name, ""))
            if _NUMBER_REMARK_KEYWORD not in remark:
                continue
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                continue
            if not re.fullmatch(r"[0-9]{4,}", str(value)):
                continue
            exprs[name] = f'datetime.now().strftime("{_NUMBER_TIMESTAMP_FORMAT}")'
    return exprs


def match_scenario_steps(
    requests: list[ParsedRequestInfo],
    api_files: list[str],
) -> tuple[list[tuple[str, APIFileInfo, ParsedRequestInfo]], list[dict[str, Any]], list[str]]:
    """第一遍匹配：为每个请求匹配 API 文件并分配步骤名。

    步骤名确定后才能构建取值计划，且类头的多 story 装饰器也需要全部
    步骤接口 URL，因此把匹配逻辑独立出来供类头渲染与步骤函数生成复用。

    Args:
        requests: HAR 请求信息列表
        api_files: API 文件路径列表

    Returns:
        (matched, step_calls, step_keys) 三元组：
        - matched: 每项 (步骤名, API 信息, 请求信息)
        - step_calls: 执行条目列表（每项 {"name": 步骤函数名, "collect": 收集配置或 None}）
        - step_keys: 与 matched 对齐的 test_data 步骤键列表
    """
    track_enabled = APIConfig.TRACK_PARAM_SOURCES()
    matched: list[tuple[str, APIFileInfo, ParsedRequestInfo]] = []
    step_calls: list[dict[str, Any]] = []
    step_keys: list[str] = []
    name_counters: dict[str, int] = {}
    used_keys: set[str] = set()
    function_step_keys: dict[str, str] = {}  # API 函数名 → 步骤键（同一 API 多次调用复用同一键）
    collect_step_names: dict[str, str] = {}  # collect_key → 步骤名（同接口多次调用合并）
    for request_info in requests:
        matched_api_file = URLMatcher.find_matching_api_file(request_info.url, api_files)
        if not matched_api_file:
            # 静默跳过会让产物少步骤，这里必须告知原因（常见：缺 API 文件或缺同名 .api.json 元数据）
            logger.warning(
                f"HAR 请求未匹配到可用的 API 文件，步骤已跳过: {request_info.method} {request_info.url}；"
                "若对应 API 文件已存在，请确认其同名 .api.json 元数据齐全"
                "（可用 har2pytest api <har> --overwrite 重新生成）"
            )
            continue
        api_info = parse_api_file(matched_api_file)
        # 从 API 文件 URL 模板提取路径参数（如 /demo/demoAction/{demoNo} → demoNo），
        # 使取值分析能把第一个步骤的路径参数提升为用例级 test_data 值
        if api_info.url:
            _, path_params = URLMatcher.match_url_pattern(request_info.url, api_info.url)
            if path_params:
                request_info.path_params = path_params
        collect_cfg = find_collect_config(request_info.url) if track_enabled else None
        if collect_cfg is not None and collect_cfg["collect_key"] in collect_step_names:
            # 同接口再次调用：复用步骤名，不新增执行条目（循环体逐文件执行）
            step_name = collect_step_names[collect_cfg["collect_key"]]
        else:
            step_name = gen_step_function_name(api_info.function_name or "", name_counters)
            if collect_cfg is not None:
                collect_step_names[collect_cfg["collect_key"]] = step_name
            step_calls.append({"name": step_name, "collect": collect_cfg})
        # 同一 API 函数多次调用时复用同一键，不同 API 函数间保证键唯一
        func_name = api_info.function_name or ""
        if func_name in function_step_keys:
            step_keys.append(function_step_keys[func_name])
        else:
            key = make_step_key(func_name, used_keys)
            function_step_keys[func_name] = key
            step_keys.append(key)
        matched.append((step_name, api_info, request_info))
    return matched, step_calls, step_keys


def gen_scenario_step_functions(
    render_ctx: dict[str, Any],
    content: list[str],
    matched: list[tuple[str, APIFileInfo, ParsedRequestInfo]],
    step_calls: list[dict[str, Any]],
    step_keys: list[str],
    class_headers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """生成场景测试步骤函数。

    基于 match_scenario_steps 的匹配结果分析步骤取值计划（哪些参数取前序
    步骤响应、哪些提升为用例级 test_data），再生成各步骤函数。

    响应收集接口（COLLECT_RESPONSE_APIS 配置命中）的多次调用合并为一个
    带循环形参的步骤函数：每次调用响应片段追加进 test_data 收集列表，
    执行段以 for 循环逐文件调用。

    Args:
        render_ctx: 模板渲染上下文
        content: 内容列表（会被修改）
        matched: match_scenario_steps 返回的匹配结果
        step_calls: match_scenario_steps 返回的执行条目列表
        step_keys: 与 matched 对齐的 test_data 步骤键列表
        class_headers: 类级别 headers

    Returns:
        执行条目列表（每项 {"name": 步骤函数名, "collect": 收集配置或 None}）
    """
    track_enabled = APIConfig.TRACK_PARAM_SOURCES()

    # 分析步骤取值计划，并在第一个步骤函数前插入 test_data 初始化
    value_plan = build_scenario_value_plan(
        [item[2] for item in matched], step_keys
    )
    # 时间对参数动态取值：start 当天零点、end 明天零点；新增类接口的
    # “编号”参数改为运行日时间戳（服务端要求新建实体编号唯一）——均为
    # 动态表达式替换录制字面量，与 list_query 产物一致内联 datetime 形态
    time_expressions = build_scenario_time_expressions(matched, value_plan)
    number_expressions = build_scenario_number_expressions(matched, value_plan)
    if track_enabled:
        expressions = {**number_expressions, **time_expressions}
        if expressions:
            _inject_time_imports(content)
        content.extend(render_test_data_init(value_plan, indent=8, time_expressions=expressions))

    # JSON 字符串子集投影的产物需要 json.dumps 重组渲染，头部补充 import json
    if any(
        src.kind == "json_projection"
        for step_ctx in value_plan.steps
        for src in step_ctx.param_sources.values()
    ):
        os_import_idx = next(
            (i for i, line in enumerate(content) if line == "import os"), 0
        )
        content.insert(os_import_idx + 1, "import json")

    # 步骤函数是测试方法内的嵌套函数，比方法定义多一级缩进
    step_prefix = "    " + render_ctx["def_prefix"]

    # 第二遍：生成步骤函数（heading + 函数体 + 断言与响应存储）；
    # 响应收集接口的重复调用只渲染一次函数定义（循环执行）
    rendered_collect: set[str] = set()
    for (step_name, api_info, request_info), step_ctx in zip(matched, value_plan.steps):
        collect_cfg = step_ctx.collect
        if collect_cfg is not None:
            collect_key = collect_cfg["collect_key"]
            if collect_key in rendered_collect:
                continue
            rendered_collect.add(collect_key)
        api_function_name = api_info.function_name or ""
        # 响应收集接口的步骤函数带文件形参（执行段 for 循环逐文件传入）
        if collect_cfg is not None:
            step_params = collect_file_field(collect_cfg)
        else:
            step_params = ""
        content.extend(
            render_lines(
                "s_step_heading.j2",
                step_description=api_info.description or "",
                step_prefix=step_prefix,
                step_name=step_name,
                step_params=step_params,
            )
        )

        gen_step_function_body(
            render_ctx, content, api_function_name, api_info, request_info,
            class_headers, value_ctx=step_ctx, collect_cfg=collect_cfg,
        )

        if collect_cfg is not None:
            # 响应收集接口：断言后把响应片段追加进 test_data 收集列表
            append_path = collect_append_path(collect_cfg)
            store_line = f"test_data[{collect_key!r}].append(data{_path_segments(tuple(append_path))})"
            code_assert = False
        else:
            # 断言后存储本步骤响应供后续步骤引用；未被引用的响应不存储
            # （避免无用响应常驻 test_data），关闭取值跟踪时保持旧输出
            if track_enabled and step_ctx.store_response:
                store_line = f"test_data[{step_ctx.step_key!r}] = data['data']"
            else:
                store_line = ""
            code_assert = True
        content.extend(
            render_lines(
                "s_step_asserts.j2",
                status_attr=f"r.{render_ctx['status_attr']}",
                json_call=render_ctx["json_call"],
                code_assert=code_assert,
                step_store_line=store_line,
            )
        )

    return step_calls


def gen_step_function_name(api_function_name: str, name_counters: dict[str, int]) -> str:
    """生成步骤函数名称（同一 API 函数第二次起加计数前缀）。"""
    count = name_counters.get(api_function_name, 0)
    name_counters[api_function_name] = count + 1
    if count == 0:
        return f"step_{api_function_name}"
    return f"step_{count}_{api_function_name}"


def _format_step_payload(
    actual_values: dict[str, Any],
    value_ctx: StepValueContext | None,
) -> str:
    """渲染步骤参数字典：有取值来源时按 test_data 引用渲染，否则普通格式化。"""
    if value_ctx is not None and value_ctx.param_sources:
        return render_param_dict_code(actual_values, value_ctx.param_sources, indent=16)
    return format_params_for_python(actual_values, indent=16)


def gen_step_function_body(
    render_ctx: dict[str, Any],
    content: list[str],
    api_function_name: str,
    api_info: APIFileInfo,
    request_info: ParsedRequestInfo | None = None,
    class_headers: dict[str, Any] | None = None,
    value_ctx: StepValueContext | None = None,
    collect_cfg: dict[str, Any] | None = None,
) -> None:
    """生成步骤函数体。

    Args:
        render_ctx: 模板渲染上下文
        content: 内容列表（会被修改）
        api_function_name: API 函数名称
        api_info: API 文件信息
        request_info: 解析后的请求信息（来自 HAR 文件，可选）
        class_headers: 类级别 headers
        value_ctx: 步骤取值上下文（有取值来源时参数改用 test_data 引用）
        collect_cfg: 响应收集配置（命中 COLLECT_RESPONSE_APIS 时非 None，
            文件字段渲染为循环形参引用，其余表单字段仍按取值来源渲染）
    """
    api_files = api_info.files
    api_data = api_info.data
    api_params = api_info.params

    # HAR 实际请求参数（complex_scenario 以 HAR 键为准）：
    # 路径参数属 params 渠道（URL f-string 引用），query 并入 body 渠道避免丢失
    har_path: dict[str, Any]
    har_query: dict[str, Any]
    har_post: Any
    if request_info:
        har_path = request_info.path_params or {}
        har_query = request_info.query_params or {}
        har_post = request_info.post_data or {}
    else:
        har_path = {}
        har_query = {}
        har_post = {}

    header_lines, headers_arg = build_step_headers_arg(api_info.headers, class_headers or {})
    if header_lines:
        content.extend(header_lines)

    # 渠道由 API 文件声明决定（与 API 函数签名一致）；载荷键以 HAR 实际请求参数为准，
    # HAR 未传的 Swagger 声明键不渲染（仅 complex_scenario 传 request_info 时生效，
    # list_query/batch 等无 HAR 场景仍渲染 API 默认值）
    if api_files:
        # 文件上传：HAR 表单字段为准；HAR 无字段时回退 API 默认 files；
        # 与 data/params 渠道一致，应用取值来源（test_data 引用）渲染
        files_payload = api_files
        if request_info is not None and isinstance(har_post, dict) and har_post:
            files_payload = har_post
        if collect_cfg is not None:
            # 响应收集接口：文件字段改由循环形参提供
            # （执行段以 for file in test_data['files'] 逐文件调用），
            # 其余表单字段仍按取值来源渲染（如 test_data['storageType']）
            file_field = collect_file_field(collect_cfg)
            collect_files_payload = dict(files_payload)
            collect_files_payload.pop(file_field, None)
            files_str = render_param_dict_code(
                collect_files_payload,
                value_ctx.param_sources if value_ctx is not None else {},
                indent=16,
                extra_items={file_field: file_field},
            )
        else:
            files_str = _format_step_payload(files_payload, value_ctx)
        template, code_kwargs = "s_step_upload.j2", {"files_code": files_str}
    elif api_data:
        if isinstance(har_post, list):
            data_str = format_parameter_value(har_post)
        elif request_info is not None and isinstance(har_post, dict):
            # 以 HAR 键为准：body 与 query 合并（post 覆盖同名 query），
            # 空 body 渲染空字典而非 Swagger 默认值
            data_str = _format_step_payload({**har_query, **har_post}, value_ctx)
        else:
            data_str = format_parameter_value(api_data)
        template, code_kwargs = "s_step_data.j2", {"data_code": data_str}
    elif api_params:
        if request_info is not None:
            params_str = _format_step_payload({**har_path, **har_query}, value_ctx)
        else:
            params_str = _format_step_payload(api_params, value_ctx)
        template, code_kwargs = "s_step_params.j2", {"params_code": params_str}
    else:
        # API 文件未声明参数渠道：按 HAR 结构与请求方法推断渠道
        # （避免 HAR 录制参数因 api.json 无声明而被静默丢弃）
        if isinstance(har_post, list):
            data_str = format_parameter_value(har_post)
            template, code_kwargs = "s_step_data.j2", {"data_code": data_str}
        elif isinstance(har_post, dict) and har_post:
            data_str = _format_step_payload({**har_query, **har_post}, value_ctx)
            template, code_kwargs = "s_step_data.j2", {"data_code": data_str}
        elif har_query and request_info is not None and request_info.method != "GET":
            # POST 空 body 带 query：并入 data（与 API 生成侧渠道决策一致）
            data_str = _format_step_payload(har_query, value_ctx)
            template, code_kwargs = "s_step_data.j2", {"data_code": data_str}
        elif har_path or har_query:
            params_str = _format_step_payload({**har_path, **har_query}, value_ctx)
            template, code_kwargs = "s_step_params.j2", {"params_code": params_str}
        else:
            template, code_kwargs = "s_step_none.j2", {}

    content.extend(
        render_lines(
            template,
            ctx=render_ctx["with_keyword"],
            function_name=api_function_name,
            headers_arg=headers_arg,
            **code_kwargs,
        )
    )


# ==================== headers 差异对比 ====================


def build_step_headers_arg(
    step_headers: dict[str, Any], class_headers: dict[str, Any] | None = None
) -> tuple[list[str], str]:
    """构建步骤调用的 headers 参数。

    Args:
        step_headers: 步骤对应 API 文件中的 headers 字典
        class_headers: 类级别 headers（差异对比基准）

    Returns:
        (额外的代码行列表, headers 参数字符串)
    """
    class_headers = class_headers or {}
    diff = {k: v for k, v in step_headers.items() if class_headers.get(k) != v}
    if not diff:
        return [], "headers=self.headers"

    # 无类级别 headers 时输出本步骤全部 headers，否则只输出差异部分
    source = diff if class_headers else step_headers
    diff_str = ", ".join(f'"{k}": {header_value_formatter(v)}' for k, v in source.items())
    if class_headers:
        line = f"            headers = {{**self.headers, {diff_str}}}"
    else:
        line = f"            headers = {{{diff_str}}}"
    return [line, ""], "headers=headers"
