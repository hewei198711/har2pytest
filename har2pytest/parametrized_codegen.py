"""参数化/列表查询模式代码生成辅助函数。

提供生成 pytest 测试用例代码片段的纯函数：导入语句、描述、list_query_data
类属性、test_0 收集用例、参数化测试方法、装饰器、方法体、断言等。

所有函数通过 ``render_ctx`` 字典接收 async_mode 相关的预计算常量
（def_prefix / body_indent / status_attr / json_call / with_keyword / async_mode），
避免依赖 TestCaseGenerator 实例。
"""

from __future__ import annotations

import os
from typing import Any

from .codegen import render_lines
from .config import APIConfig
from .time_pair import TimePairContext
from .utils import (
    EPOCH_MS_FORMAT,
    EPOCH_S_FORMAT,
    extract_service_package,
    format_parameter_value,
    header_value_formatter,
    parse_api_file,
    sanitize_param_name,
    sanitize_remark,
)
from .value_pair import ValuePairContext

# ==================== render_ctx 构建 ====================


def build_render_ctx(async_mode: bool, api_dir: str) -> dict[str, Any]:
    """构建模板渲染上下文字典。

    Args:
        async_mode: 是否为异步模式
        api_dir: API 文件目录路径（用于推导 import 前缀包名）

    Returns:
        包含 def_prefix / body_indent / status_attr / json_call /
        with_keyword / async_mode / api_dir 的字典
    """
    return {
        "def_prefix": "    async def " if async_mode else "    def ",
        "body_indent": "        ",
        "status_attr": "status" if async_mode else "status_code",
        "json_call": "await r.json()" if async_mode else "r.json()",
        "with_keyword": "async with" if async_mode else "with",
        "async_mode": async_mode,
        "api_dir": api_dir,
    }


# ==================== datetime 导入辅助 ====================


def insert_datetime_import(content: list[str]) -> None:
    """在 ``import os`` 后插入 ``from datetime import datetime``。

    统一 batch/HAR 两条路径的 datetime 导入逻辑，避免重复代码。

    Args:
        content: 已生成的代码行列表（就地修改）
    """
    os_import_idx = next(
        (i for i, line in enumerate(content) if line == "import os"), 0
    )
    content.insert(os_import_idx + 1, "from datetime import datetime")


# ==================== 导入与描述 ====================


def gen_test_case_imports(
    render_ctx: dict[str, Any],
    api_files: list[str] | None = None,
    service_package: str | None = None,
    function_name: str | None = None,
    task_id: str | None = None,
    is_list_query: bool = False,
) -> list[str]:
    """生成测试用例的导入部分。

    Args:
        render_ctx: 模板渲染上下文
        api_files: API 文件路径列表（用于多函数导入）
        service_package: 服务包名称（用于单函数导入）
        function_name: API 函数名称（用于单函数导入）
        task_id: 任务 ID
        is_list_query: 是否为 list_query 模式

    Returns:
        导入语句列表
    """
    content = [
        "import os",
    ]
    if is_list_query:
        # list_query_data 类属性注解 dict[str, Any] 依赖：test_0 收集逻辑会把响应中
        # str/int/float 类型的字段值写入 list_query_data，与初始 str/list 值类型混合，
        # 值类型须为 Any 才能通过类型检查（insert_datetime_import 按 import os 定位插入）
        content.append("from typing import Any")
    content.append("")

    api_dir = render_ctx["api_dir"]
    async_mode = render_ctx["async_mode"]
    base_pkg = os.path.basename(api_dir) or APIConfig.DEFAULT_API_DIR()

    content.extend(
        [
            "import pytest",
            "import allure",
            "from allure_commons.types import Severity",
            "",
        ]
    )

    if async_mode:
        content.extend(
            [
                "from har2pytest.client import client, async_client",
                "client.set_client(async_client)",
                "",
            ]
        )

    if is_list_query:
        # test_0 收集逻辑收口到 pytest_utils.collect_list_query_data，产物只调用；
        # 断言侧明细提取统一用 extract_list_items（兼容 lists/list/records 等键名）
        content.extend(
            [
                "from har2pytest.pytest_utils import collect_list_query_data, extract_list_items",
                "",
            ]
        )

    if api_files:
        service_imports: dict[str | None, list[str]] = {}
        for api_file in api_files:
            result = parse_api_file(api_file)
            func_name = result.function_name
            if func_name:
                pkg = extract_service_package(api_file, api_dir)
                if pkg not in service_imports:
                    service_imports[pkg] = []
                service_imports[pkg].append(func_name)

        for pkg, functions in service_imports.items():
            if pkg is None:
                for func in functions:
                    content.append(f"from {base_pkg} import {func}")
                    content.append("")
            elif len(functions) > 1:
                content.append(f"from {base_pkg}.{pkg} import (")
                for func in functions:
                    content.append(f"    {func},")
                content.append(")")
                content.append("")
            else:
                content.append(f"from {base_pkg}.{pkg} import {functions[0]}")
                content.append("")
    elif function_name:
        if service_package is not None and service_package.isidentifier():
            content.append(f"from {base_pkg}.{service_package} import {function_name}")
        else:
            content.append(f"from {base_pkg} import {function_name}")
        content.append("")

    if task_id:
        content.append(f"@pytest.mark.{task_id}")

    if is_list_query:
        content.append("@pytest.mark.test_list_query")

    return content


def gen_allure_description(
    api_url: str,
    api_description: str = "",
    param_remarks: dict[str, Any] | None = None,
) -> str:
    """生成 @allure.description 装饰器代码行。

    Args:
        api_url: 接口地址
        api_description: 接口名称/描述
        param_remarks: 参数备注字典

    Returns:
        单行 @allure.description(...) 代码字符串
    """
    desc_lines = [f"接口说明：\n- 接口名称：{api_description}", f"- 接口地址：{api_url}"]
    if param_remarks:
        desc_lines.append("")
        desc_lines.append("主要参数说明：")
        for param_name, remark in param_remarks.items():
            desc_lines.append(f"- {param_name}：{sanitize_remark(remark) or '# TODO 请填写参数备注'}")
    return f'@allure.description("""{chr(10).join(desc_lines)}""")'


def gen_test_case_description(
    render_ctx: dict[str, Any],
    api_urls: list[str],
    service_package: str,
    severity: str = "NORMAL",
    api_description: str = "",
    param_remarks: dict[str, Any] | None = None,
    api_headers: dict[str, Any] | None = None,
) -> list[str]:
    """生成测试用例的描述部分。

    Args:
        render_ctx: 模板渲染上下文
        api_urls: 接口 URL 列表，每个接口渲染为一个 story（单接口场景传单元素列表）；
            列表首个元素同时用作 @allure.description 中的主接口地址
        service_package: 服务包名称
        severity: 测试用例严重级别
        api_description: 接口名称/描述
        param_remarks: 参数备注字典
        api_headers: API 文件中的 headers 字典

    Returns:
        描述语句列表
    """
    description = ""
    if api_description:
        description = gen_allure_description(api_urls[0], api_description, param_remarks)
    header_items = []
    if api_headers:
        header_items = [(key, header_value_formatter(value)) for key, value in api_headers.items()]

    content = render_lines(
        "tc_description.j2",
        severity=severity,
        service_package=service_package,
        api_urls=api_urls,
        api_description=description,
        header_items=header_items,
    )
    if not content or content[-1] != "":
        content.append("")
    return content


# ==================== list_query_data + test_0 收集 ====================


def gen_list_query_data_class_attr(
    api_params: dict[str, Any],
    param_values: dict[str, list[Any]],
    tp_ctx: TimePairContext,
    vp_ctx: ValuePairContext | None = None,
) -> list[str]:
    """生成 list_query_data 类属性。

    分页参数从配置获取默认值。时间对参数用 datetime 动态计算：
    start 取当年1月1日，end 取当前时间。单时间参数按 range 标记：
    True 注入"当年起点,今天"逗号区间，False 注入当前单值。
    数值对参数基线置 None，由 test_0 收集响应 min/max 动态提供。

    Args:
        api_params: API 文件中的所有参数
        param_values: 参数枚举值字典
        tp_ctx: 时间对统一上下文
        vp_ctx: 数值对统一上下文（可选）

    Returns:
        list_query_data 类属性代码行列表
    """
    data_items: list[tuple[str, str]] = []
    vp_ctx = vp_ctx or ValuePairContext()

    for param_name, param_value in api_params.items():
        if APIConfig.is_pagination_param(param_name):
            pagination_default = APIConfig.get_pagination_default_value(param_name)
            if pagination_default is not None:
                data_items.append((param_name, str(pagination_default)))
            continue

        if param_name in vp_ctx.all_names:
            # 数值对基线不写死：test_0 收集响应词干字段 min/max 后覆盖，
            # 未收集到时保持 None（消费侧降级跳过验证）
            data_items.append((param_name, "None"))
            continue

        if param_name in tp_ctx.param_role:
            role, fmt = tp_ctx.param_role[param_name]
            if fmt in (EPOCH_MS_FORMAT, EPOCH_S_FORMAT):
                # epoch 时间戳对（integer 数值声明）：start 取当年 1 月 1 日
                # 0 点、end 取当前时间，转时间戳取整；毫秒乘 1000。绝不渲染
                # 日期字符串（数值参数会被服务端拒绝）
                scale = " * 1000" if fmt == EPOCH_MS_FORMAT else ""
                if role == "start":
                    expr = f"int(datetime(datetime.now().year, 1, 1).timestamp(){scale})"
                else:
                    expr = f"int(datetime.now().timestamp(){scale})"
            elif role == "start":
                expr = f'datetime(datetime.now().year, 1, 1).strftime("{fmt}")'
            else:
                expr = f'datetime.now().strftime("{fmt}")'
            data_items.append((param_name, expr))
            continue

        if param_name in tp_ctx.single_params:
            # 单时间参数：备注声明逗号分隔区间时取"当年起点,今天"，否则取当前单值
            fmt, is_range = tp_ctx.single_params[param_name]
            if is_range:
                expr = (
                    f'datetime(datetime.now().year, 1, 1).strftime("{fmt}")'
                    f' + "," + datetime.now().strftime("{fmt}")'
                )
            else:
                expr = f'datetime.now().strftime("{fmt}")'
            data_items.append((param_name, expr))
            continue

        if param_name in param_values and param_values[param_name]:
            values = param_values[param_name]
            # 单值参数解包为纯值，多值参数保持列表；数组类型参数（默认值为 list）
            # 始终保持列表：方法体以 [值] 形式传参，parametrize 逐值迭代
            if isinstance(param_value, list) or len(values) > 1:
                rendered = repr(values)
            else:
                rendered = repr(values[0])
            data_items.append((param_name, rendered))
            continue

        data_items.append((param_name, format_parameter_value(param_value)))

    return render_lines("p_list_query_data.j2", data_items=data_items)


def gen_test_0_collect_response_data(
    render_ctx: dict[str, Any],
    api_description: str,
    function_name: str,
    param_var_name: str,
    api_params: dict[str, Any],
    extra_time_params: list[str] | None = None,
    value_pairs: dict[str, dict[str, str]] | None = None,
    field_map: dict[str, str] | None = None,
) -> list[str]:
    """生成 test_0 "获取响应数据" 用例。

    发送默认查询（参数值已由调用方覆盖 constant_params），遍历响应收集字段值到
    list_query_data。分页参数优先使用传入的实际值（含 constant_params 覆盖值），
    缺失时回退配置默认值；时间参数由调用方统一置 ""（datetime 表达式仅由
    list_query_data 类属性提供），本函数直接透传 api_params 中的值。

    Args:
        render_ctx: 模板渲染上下文
        api_description: API 描述信息
        function_name: API 函数名称
        param_var_name: 调用参数名（data 或 params）
        api_params: API 文件中的所有参数（已含 constant_params 覆盖值）
        extra_time_params: 时间参数名列表（可选，TIME_PARAMS 闸门未命中的
            时间对 start/end 成员与单时间参数，需额外传入
            collect_list_query_data 豁免响应收集）
        value_pairs: 数值对元数据（可选，传入 collect_list_query_data
            按词干字段聚合响应 min/max 作为 Start/End 基线）
        field_map: 参数名到响应字段名的显式映射（可选，来自 api.json 手工
            补充；三级自动匹配落空时 collect_list_query_data 靠它对齐）

    Returns:
        test_0 用例代码行列表
    """
    data_items: list[tuple[str, str]] = []
    for param_name, param_value in api_params.items():
        if APIConfig.is_pagination_param(param_name):
            # 已有实际值（含 constant_params 覆盖值）时直接使用，
            # 否则回退配置默认值，保证与参数化方法体取值一致
            if param_value not in (None, ""):
                data_items.append((param_name, format_parameter_value(param_value)))
            else:
                pagination_default = APIConfig.get_pagination_default_value(param_name)
                if pagination_default is not None:
                    data_items.append((param_name, str(pagination_default)))
            continue
        data_items.append((param_name, format_parameter_value(param_value)))

    return render_lines(
        "p_test_0_collect.j2",
        api_description=sanitize_remark(api_description),
        def_prefix=render_ctx["def_prefix"],
        function_name=function_name,
        body_indent=render_ctx["body_indent"],
        param_var_name=param_var_name,
        data_items=data_items,
        status_attr=render_ctx["status_attr"],
        json_call=render_ctx["json_call"],
        with_keyword=render_ctx["with_keyword"],
        extra_time_params_repr=repr(sorted(extra_time_params)) if extra_time_params else "",
        value_pairs_repr=repr(value_pairs) if value_pairs else "",
        field_map_repr=repr(field_map) if field_map else "",
    )


# ==================== batch 模式参数化测试方法 ====================


def gen_batch_parametrized_test_methods(
    render_ctx: dict[str, Any],
    param_items: list[dict[str, Any]],
    api_description: str,
    function_name: str,
    param_var_name: str,
    param_values: dict[str, list[Any]],
    param_remarks: dict[str, Any] | None = None,
    time_pair_ctx: TimePairContext | None = None,
    value_pair_ctx: ValuePairContext | None = None,
    field_map: dict[str, str] | None = None,
) -> list[str]:
    """生成 batch 模式下的参数化测试方法。

    枚举参数用 parametrize，非枚举参数用运行时取值（从 list_query_data）。
    时间对参数合并为单个测试方法，同时传 start 和 end 参数。
    数值对参数同样合并为区间组合方法，断言响应值落在搜索区间内。

    Args:
        render_ctx: 模板渲染上下文
        param_items: 参数化数据列表
        api_description: API 描述信息
        function_name: API 函数名称
        param_var_name: 调用参数名（data 或 params）
        param_values: 参数枚举值字典
        param_remarks: 参数备注字典（可选）
        time_pair_ctx: 时间对统一上下文（可选）
        value_pair_ctx: 数值对统一上下文（可选）
        field_map: 参数名到响应字段名的显式映射（可选，断言侧字段匹配
            优先用它对齐响应记录字段）

    Returns:
        测试方法代码行列表
    """
    content: list[str] = []
    tp_ctx = time_pair_ctx or TimePairContext()
    vp_ctx = value_pair_ctx or ValuePairContext()
    remarks = param_remarks or {}
    field_map = field_map or {}
    idx = 1

    for item in param_items:
        param_name = item["param_name"]
        if param_name in tp_ctx.end_names or param_name in vp_ctx.end_names:
            continue

        other_params = item["other_params"]
        is_enum_param = param_name in param_values and bool(param_values[param_name])
        is_time_pair_start = param_name in tp_ctx.start_to_end
        is_value_pair_start = param_name in vp_ctx.start_to_end

        if is_value_pair_start:
            # 数值对区间组合用例：Start/End 同传（基线由 test_0 收集 min/max），
            # 断言按词干匹配响应字段并验证落在区间内
            end_param = vp_ctx.start_to_end[param_name]
            vp_data_items: list[tuple[str, str]] = []
            for k, v in other_params.items():
                if k == end_param:
                    continue
                vp_data_items.append((k, format_parameter_value(v)))
            vp_data_items.insert(0, (param_name, f'self.list_query_data["{param_name}"]'))
            vp_data_items.insert(1, (end_param, f'self.list_query_data["{end_param}"]'))

            # 标题去掉备注末尾的"起/止"方向标记，避免"金额-起-金额-止"冗余
            vp_title = sanitize_remark(remarks.get(param_name, param_name))
            if " " in vp_title:
                vp_title = vp_title.split(" ")[0]
            for suffix in ("-起", "起", "-止", "止"):
                if vp_title.endswith(suffix):
                    vp_title = vp_title[: -len(suffix)]
                    break

            start_ref = f'self.list_query_data["{param_name}"]'
            end_ref = f'self.list_query_data["{end_param}"]'
            range_assert = (
                f"assert v is None or float({start_ref}) <= float(v) <= float({end_ref}), "
                f"f'字段 {{k}} 值 {{v}} 不在搜索区间 {param_name}={{{start_ref}}} ~ {end_param}={{{end_ref}}}'"
            )
            content.extend(
                render_lines(
                    "p_runtime_value_method.j2",
                    api_description=sanitize_remark(api_description),
                    title_param=vp_title,
                    def_prefix=render_ctx["def_prefix"],
                    idx=idx,
                    function_name=function_name,
                    body_indent=render_ctx["body_indent"],
                    param_var_name=param_var_name,
                    data_items=vp_data_items,
                    status_attr=render_ctx["status_attr"],
                    json_call=render_ctx["json_call"],
                    search_enabled=False,
                    param_name=param_name,
                    param_name_lower=param_name.lower(),
                    verify_assert="",
                    with_keyword=render_ctx["with_keyword"],
                    range_check={
                        "start": param_name,
                        "end": end_param,
                        # field_map 映射优先：参数名与响应字段名不同名时（如
                        # monthExchangeAmtStart 对应 monthReturnAmt），区间断言
                        # 按映射值匹配响应字段，否则回退词干匹配
                        "field": (
                            field_map.get(param_name)
                            or field_map.get(end_param)
                            or vp_ctx.start_to_base[param_name]
                        ).lower(),
                        "assert_line": range_assert,
                    },
                )
            )

        elif is_time_pair_start:
            end_param = tp_ctx.start_to_end[param_name]
            tp_data_items: list[tuple[str, str]] = []
            for k, v in other_params.items():
                if k == end_param:
                    continue
                tp_data_items.append((k, format_parameter_value(v)))
            tp_data_items.insert(0, (param_name, f'self.list_query_data["{param_name}"]'))
            tp_data_items.insert(1, (end_param, f'self.list_query_data["{end_param}"]'))

            start_title = sanitize_remark(remarks.get(param_name, param_name))
            end_title = sanitize_remark(remarks.get(end_param, end_param))
            if " " in start_title:
                start_title = start_title.split(" ")[0]
            if " " in end_title:
                end_title = end_title.split(" ")[0]
            combined_title = f"{start_title}-{end_title}"

            content.extend(
                render_lines(
                    "p_runtime_value_method.j2",
                    api_description=sanitize_remark(api_description),
                    title_param=combined_title,
                    def_prefix=render_ctx["def_prefix"],
                    idx=idx,
                    function_name=function_name,
                    body_indent=render_ctx["body_indent"],
                    param_var_name=param_var_name,
                    data_items=tp_data_items,
                    status_attr=render_ctx["status_attr"],
                    json_call=render_ctx["json_call"],
                    search_enabled=False,
                    param_name=param_name,
                    param_name_lower=param_name.lower(),
                    verify_assert="",
                    with_keyword=render_ctx["with_keyword"],
                    range_check=None,
                )
            )

        elif is_enum_param:
            # 组合参数判定依据值的嵌套结构（首元素为 list/tuple），而非仅凭键名含逗号
            is_combo = "," in param_name and isinstance(param_values[param_name][0], (list, tuple))
            if is_combo:
                # 组合参数：拆分参数名并生成静态参数化列表（list_query_data 无组合键，
                # 不可运行时引用），other_params 排除子参数避免重复键覆盖参数化值
                content.extend(
                    gen_parametrize_decorator(param_name, param_values[param_name], is_combination=True)
                )
                combo_names = {n.strip() for n in param_name.split(",")}
                other_params = {k: v for k, v in other_params.items() if k not in combo_names}
            else:
                content.append(
                    f'    @pytest.mark.parametrize("{sanitize_param_name(param_name)}", list_query_data["{param_name}"])'
                )
            content.extend(
                gen_test_method_definition(
                    render_ctx, api_description, param_name, remarks, function_name, idx, is_combination=is_combo
                )
            )
            content.extend(
                gen_test_method_body(
                    render_ctx,
                    param_var_name,
                    param_name,
                    other_params,
                    is_combination=is_combo,
                    is_array_param=item.get("is_array_param", False),
                )
            )
            content.extend(
                gen_test_method_assertions(
                    render_ctx, function_name, param_var_name, param_name,
                    is_array_param=item.get("is_array_param", False),
                    field_map=field_map,
                )
            )
        else:
            data_items: list[tuple[str, str]] = []
            for k, v in other_params.items():
                data_items.append((k, format_parameter_value(v)))
            data_items.insert(0, (param_name, f'self.list_query_data["{param_name}"]'))

            title_param = sanitize_remark(remarks.get(param_name, param_name))
            if " " in title_param:
                title_param = title_param.split(" ")[0]

            search_enabled = "," not in param_name
            # 数组判定以 Swagger 默认值形态（is_array_param）为准，兼容旧 List 后缀启发式；
            # 复数 s 后缀参数（companyCodes/orderTypes）不能靠 endswith("s") 猜（误伤 status）
            is_list_param = item.get("is_array_param", False) or param_name.lower().endswith("list")
            verify_assert = ""
            if search_enabled:
                if is_list_param:
                    # List 集合参数期望值是列表（收集时包装），断言逐元素比较
                    verify_assert = (
                        f'assert v is None or any(str(v) == str(x) for x in self.list_query_data["{param_name}"]), '
                        f"f'字段 {{k}} 值 {{v}} 与搜索条件 {param_name}={{self.list_query_data[\"{param_name}\"]}} 不一致'"
                    )
                else:
                    verify_assert = (
                        f'assert v is None or str(v) == str(self.list_query_data["{param_name}"]), '
                        f"f'字段 {{k}} 值 {{v}} 与搜索条件 {param_name}={{self.list_query_data[\"{param_name}\"]}} 不一致'"
                    )

            # field_map 映射字段名与参数名/singular_name 不同时才有额外匹配价值
            mapped_field = ""
            candidate = field_map.get(param_name, "").lower()
            if candidate and candidate not in {param_name.lower(), _array_singular_field(param_name)}:
                mapped_field = candidate

            content.extend(
                render_lines(
                    "p_runtime_value_method.j2",
                    api_description=sanitize_remark(api_description),
                    title_param=title_param,
                    def_prefix=render_ctx["def_prefix"],
                    idx=idx,
                    function_name=function_name,
                    body_indent=render_ctx["body_indent"],
                    param_var_name=param_var_name,
                    data_items=data_items,
                    status_attr=render_ctx["status_attr"],
                    json_call=render_ctx["json_call"],
                    search_enabled=search_enabled,
                    param_name=param_name,
                    param_name_lower=param_name.lower(),
                    verify_assert=verify_assert,
                    with_keyword=render_ctx["with_keyword"],
                    list_suffix=is_list_param,
                    singular_name=_array_singular_field(param_name) if is_list_param else "",
                    mapped_field=mapped_field,
                    range_check=None,
                )
            )

        idx += 1

    return content


# ==================== 参数化测试辅助方法 ====================


def gen_parametrize_decorator(
    param_name: str, param_values: list[Any], is_combination: bool
) -> list[str]:
    """生成 @pytest.mark.parametrize 装饰器。"""
    parametrize_values = gen_parametrize_values(param_values, is_combination)

    if is_combination:
        safe_names = [sanitize_param_name(n.strip()) for n in param_name.split(",")]
        arg_names = ", ".join(safe_names)
    else:
        arg_names = sanitize_param_name(param_name)
    return render_lines(
        "p_parametrize_decorator.j2",
        arg_names=arg_names,
        values=parametrize_values,
        # 组合参数末项保留尾逗号（ruff magic trailing comma）：否则 format_directory
        # 的 ruff format 会把能容纳进行宽的多行值列表压回一行，丢失逐组一行的可读形态；
        # 单参数枚举列表保持紧凑形态不加尾逗号
        trailing_comma=is_combination,
    )


def gen_parametrize_values(param_values: list[Any], is_combination: bool) -> list[str]:
    """生成参数化值列表。"""
    parametrize_values: list[str] = []
    if is_combination:
        for value_tuple in param_values:
            formatted_values = [format_parameter_value(v) for v in value_tuple]
            parametrize_values.append(f"({', '.join(formatted_values)})")
    else:
        for value in param_values:
            formatted_value = format_parameter_value(value)
            parametrize_values.append(formatted_value)
    return parametrize_values


def gen_test_method_definition(
    render_ctx: dict[str, Any],
    api_description: str,
    param_name: str,
    param_remarks: dict[str, Any],
    function_name: str,
    param_count: int,
    is_combination: bool,
) -> list[str]:
    """生成参数化测试方法定义（标题 + def 行）。"""
    if is_combination:
        param_names = param_name.split(",")
        safe_names = [sanitize_param_name(p) for p in param_names]
        param_descriptions = []
        for p in param_names:
            desc = sanitize_remark(param_remarks.get(p, p))
            if "-" in desc:
                desc = desc.split("-")[0]
            param_descriptions.append(desc)
        title_param = "-".join(param_descriptions)
    else:
        safe_names = [sanitize_param_name(param_name)]
        title_param = sanitize_remark(param_remarks.get(param_name, param_name))
        if " " in title_param:
            title_param = title_param.split(" ")[0]

    return render_lines(
        "p_test_method_definition.j2",
        api_description=sanitize_remark(api_description),
        title_param=title_param,
        def_prefix=render_ctx["def_prefix"],
        function_name=function_name,
        idx=param_count,
        safe_names=safe_names,
    )


def _array_singular_field(param_name: str) -> str:
    """数组参数的单数响应字段候选名（小写）。

    响应记录字段通常用单数命名（companyCodes ↔ companyCode、
    demoCodeList ↔ demoCode）：优先去 list 后缀，再去复数 s 后缀。
    仅对数组参数调用，避免 status 这类以 s 结尾的标量词被误截。
    """
    lower = param_name.lower()
    if lower.endswith("list"):
        return lower.removesuffix("list")
    return lower.removesuffix("s")


def gen_test_method_body(
    render_ctx: dict[str, Any],
    param_var_name: str,
    param_name: str,
    other_params: dict[str, Any],
    is_combination: bool,
    is_array_param: bool = False,
) -> list[str]:
    """生成测试方法体。"""
    ctx = build_param_dict_context(param_name, other_params, is_combination, is_array_param)
    body_lines = render_lines(
        "p_method_body.j2",
        leading_blank=False,
        param_var_name=param_var_name,
        **ctx,
    )
    return ["", *body_lines]


def build_param_dict_context(
    param_name: str, other_params: dict[str, Any], is_combination: bool, is_array_param: bool = False
) -> dict[str, Any]:
    """构建参数化数据字典模板的渲染上下文。"""
    if is_combination:
        param_pairs = [(key, sanitize_param_name(key)) for key in param_name.split(",")]
        combo_ctx: dict[str, Any] = {"param_pairs": param_pairs}
    else:
        combo_ctx = {"param_name": param_name, "param_safe": sanitize_param_name(param_name)}
    other_items = [(key, repr(value) if isinstance(value, str) else str(value)) for key, value in other_params.items()]
    return {
        "is_combination": is_combination,
        "is_array_param": is_array_param,
        "other_items": other_items,
        **combo_ctx,
    }


def gen_test_method_assertions(
    render_ctx: dict[str, Any],
    function_name: str,
    param_var_name: str,
    param_name: str = "",
    is_array_param: bool = False,
    field_map: dict[str, str] | None = None,
) -> list[str]:
    """生成测试方法断言部分。

    field_map 中有该参数的映射时（如 {"like": "invoiceSensitive"}），断言
    侧字段匹配在参数名/singular_name 之外追加映射字段名，保证与响应记录
    字段名无子串关系时验证不落空。
    """
    search_enabled = bool(param_name) and not APIConfig.is_time_param(param_name) and "," not in param_name
    safe_name = sanitize_param_name(param_name) if param_name else ""
    verify_assert = ""
    if search_enabled:
        verify_assert = (
            f"assert v is None or str(v) == str({safe_name}), "
            f"f'字段 {{k}} 值 {{v}} 与搜索条件 {safe_name}={{{safe_name}}} 不一致'"
        )
    # 数组判定与运行时路径同契约：Swagger 形态优先，兼容旧 List 后缀启发式
    list_suffix = search_enabled and (is_array_param or param_name.lower().endswith("list"))
    singular_name = _array_singular_field(param_name) if list_suffix else ""
    # field_map 映射字段名与参数名/singular_name 不同时才有额外匹配价值
    mapped_field = ""
    if param_name and field_map:
        candidate = field_map.get(param_name, "").lower()
        if candidate and candidate not in {param_name.lower(), singular_name}:
            mapped_field = candidate
    content = render_lines(
        "p_test_method_assertions.j2",
        async_mode=render_ctx["async_mode"],
        function_name=function_name,
        param_var_name=param_var_name,
        search_enabled=search_enabled,
        search_param=param_name.lower() if search_enabled else "",
        verify_assert=verify_assert,
        list_suffix=list_suffix,
        singular_name=singular_name,
        mapped_field=mapped_field,
    )
    content.append("")
    return content
