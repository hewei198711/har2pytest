"""测试 har2pytest.testcase_generator 模块中参数化列表、复杂场景、批量三种测试用例模式的生成、参数标准化、描述构建、步骤函数体构建、URL 匹配与模式决策的功能与边界。"""

import asyncio
import json
import logging
import os
from pathlib import Path

import allure
import pytest

from har2pytest.api_metadata import write_api_metadata
from har2pytest.config import APIConfig
from har2pytest.models import APIFileInfo, ParsedRequestInfo
from har2pytest.param_builder import build_param_items_from_api, normalize_params_for_parametrization
from har2pytest.parametrized_codegen import (
    build_render_ctx,
    gen_allure_description,
    gen_parametrize_decorator,
    gen_parametrize_values,
    gen_test_case_description,
    gen_test_case_imports,
    gen_test_method_assertions,
    gen_test_method_body,
    gen_test_method_definition,
)
from har2pytest.scenario_codegen import (
    _apply_db_example_values,
    build_scenario_number_expressions,
    build_scenario_time_expressions,
    build_step_headers_arg,
    gen_scenario_test_method_definition,
    gen_step_function_body,
    gen_step_function_name,
)
from har2pytest.step_values import ScenarioValuePlan
from har2pytest.testcase_generator import TestCaseGenerator
from har2pytest.utils import MANUAL_KEEP_MARKER, format_params_for_python, parse_api_file, parse_state_values


def _write_api_sidecar(
    api_file,
    *,
    url,
    description="",
    function_name=None,
    method=None,
    param_remarks=None,
    params=None,
    param_values=None,
    data=None,
    files=None,
    headers=None,
    har_param_values=None,
    har_params=None,
    har_time_pairs=None,
    constant_params=None,
    time_pairs=None,
    field_map=None,
):
    """为手写的 API 模块写同名 ``.api.json`` 元数据。

    parse_api_file 现在只读 ``<module>.api.json``（不再解析 .py 源码/docstring），
    因此每个测试手写的 API 文件都需补一份元数据来表达原断言所需信息：url 必填
    （缺失会让 parse_api_file 抛 ValueError），description 对应原 docstring 第一行，
    data/params/files/headers 对应原模块级赋值，param_remarks 对应原行内 # 备注。

    Returns:
        str: 写出的元数据文件路径。
    """
    meta_file = write_api_metadata(
        str(api_file),
        function_name=function_name,
        url=url,
        description=description,
        method=method,
        param_remarks=param_remarks,
        params=params,
        param_values=param_values,
        data=data,
        files=files,
        headers=headers,
        har_param_values=har_param_values,
        har_params=har_params,
        har_time_pairs=har_time_pairs,
        constant_params=constant_params,
        time_pairs=time_pairs,
        field_map=field_map,
    )
    return meta_file


def _make_har_entry(url, method="GET", headers=None, query_string=None, post_data=None, status=200, time_ms=100, response_text="{}"):
    """构造单条 HAR entry dict。"""
    request = {"url": url, "method": method, "headers": headers or []}
    if query_string is not None:
        request["queryString"] = query_string
    if post_data is not None:
        request["postData"] = post_data
    return {
        "_resourceType": "xhr",
        "request": request,
        "response": {"status": status, "content": {"text": response_text}},
        "time": time_ms,
    }


@pytest.fixture
def write_har(tmp_path):
    """工厂 fixture：将 entries 列表写入临时 HAR 文件并返回路径。"""
    def _write(entries, filename="test.har"):
        har_data = {"log": {"entries": entries}}
        har_path = tmp_path / filename
        har_path.write_text(json.dumps(har_data, ensure_ascii=False), encoding="utf-8")
        return har_path
    return _write


@pytest.fixture
def pagination_config(monkeypatch):
    """临时把 PAGINATION_PARAMS 设为 pageNum/pageSize（字典格式，monkeypatch 自动恢复）。"""
    APIConfig.get_config("PAGINATION_PARAMS")  # 确保配置已加载
    # 取局部引用并断言，避免 IDE 把 APIConfig._config 判为 None 类型
    config = APIConfig._config
    assert config is not None
    monkeypatch.setitem(config, "PAGINATION_PARAMS", {"pageNum": 1, "pageSize": 10})


# 手写 API 模块的 .py 内容仅作占位（parse_api_file 只读同名 .api.json 元数据），
# 重复出现的模块体提取为常量，避免各测试中的冗余粘贴。
_USER_LOGIN_PY = '''def user_login(data=data, token=token):
    """
    用户登录
    /api/user/login
    """
    url = "/api/user/login"
    headers = {}
    return client.post(url=url, headers=headers, json=data)
'''

_FILE_UPLOAD_PY = '''files = {
    "file": "(binary)",
}

def file_upload(files=files, headers=headers):
    """
    文件上传
    /api/upload
    """
    url = "/api/upload"
    return client.post(url=url, headers=headers, data=files)
'''


# ==================== 格式化参数测试 ====================


@allure.feature("测试用例生成器")
@allure.story("格式化参数")
@allure.title("测试格式化参数为测试用例中的参数字符串")
@pytest.mark.parametrize("params,checks", [
    ({}, ["== {}"]),
    ({"keyword": "TS001", "pageNum": 1}, ["keyword", "TS001", "pageNum", "1"]),
    ({"name": "test<script>", "path": "/api/test"}, ["name", "path"]),
    ({"name": "", "value": None}, ["name", "value"]),
])
def test_format_test_case_params(params, checks):
    result = format_params_for_python(params)
    for check in checks:
        if check.startswith("== "):
            assert result == check[3:]
        else:
            assert check in result


@allure.feature("测试用例生成器")
@allure.story("处理参数到映射")
@allure.title("测试处理参数到映射")
def test_normalize_params_for_parametrization(monkeypatch):
    # commitDateBegin/End 是否归入时间参数取决于 TIME_PARAMS 关键字，显式声明以免
    # 断言随外部配置变化（单元测试须自包含）
    APIConfig.get_config("TIME_PARAMS")
    assert APIConfig._config is not None
    monkeypatch.setitem(
        APIConfig._config,
        "TIME_PARAMS",
        ["starttime", "endtime", "datebegin", "dateend"],
    )
    requests_params = [
        {"keyword": "TS001"},
        {"keyword": "TS002"},
        {"keyword": "TS001"},
    ]
    result = normalize_params_for_parametrization(requests_params)
    assert len(result) == 1
    assert "keyword" in result[0]
    assert len(result[0]["keyword"]) == 2
    assert "TS001" in result[0]["keyword"]
    assert "TS002" in result[0]["keyword"]

    requests_params = [
        {"startNum": "2026-01-01", "endNum": "2026-01-31"},
        {"startNum": "2026-02-01", "endNum": "2026-02-28"},
    ]
    result = normalize_params_for_parametrization(requests_params)
    assert len(result) == 1
    assert any("startNum" in key and "endNum" in key for key in result[0])
    for key in result[0]:
        if "startNum" in key and "endNum" in key:
            assert len(result[0][key]) == 2

    requests_params = [
        {"ids": [1, 2, 3]},
        {"ids": [1, 2, 3]},
        {"ids": [4, 5, 6]},
    ]
    result = normalize_params_for_parametrization(requests_params)
    assert len(result) == 1
    assert "ids" in result[0]
    assert len(result[0]["ids"]) == 2

    requests_params = [
        {"orderStatusList": [1, 2], "customerSourceList": [0, 1]},
        {"orderStatusList": [1, 2], "customerSourceList": [0, 1]},
        {"orderStatusList": [3, 4], "customerSourceList": [2, 4]},
    ]
    result = normalize_params_for_parametrization(requests_params)
    assert len(result) == 1
    assert any("orderStatusList" in key and "customerSourceList" in key for key in result[0])
    for key in result[0]:
        if "orderStatusList" in key and "customerSourceList" in key:
            assert len(result[0][key]) == 2

    requests_params = [
        {"customerType": 1, "customerSourceList": [], "orderStatusList": []},
        {"customerType": 2, "customerSourceList": [], "orderStatusList": []},
        {"customerType": 3, "customerSourceList": [], "orderStatusList": []},
        {"customerType": 4, "customerSourceList": [], "orderStatusList": []},
        {"creatorCard": "3000470099", "customerSourceList": [], "orderStatusList": []},
        {
            "commitDateBegin": "2026-04-01",
            "commitDateEnd": "2026-04-29",
            "customerSourceList": [],
            "orderStatusList": [],
        },
    ]
    result = normalize_params_for_parametrization(requests_params)
    # commitDateBegin/End 命中 TIME_PARAMS 闸门（datebegin/dateend），归时间参数
    # 不参与参数化，末条请求无有效参数被跳过，只剩 customerType/creatorCard 两项
    assert len(result) == 2

    customer_type_item = next(
        (item for item in result if item["param_name"] == "customerType"), None
    )
    assert customer_type_item is not None
    assert len(customer_type_item["customerType"]) == 4

    creator_card_item = next(
        (item for item in result if item["param_name"] == "creatorCard"), None
    )
    assert creator_card_item is not None
    assert len(creator_card_item["creatorCard"]) == 1

    # 时间参数不出现在任何参数化项的变量键中（动态值由 list_query_data datetime 提供）
    assert all(
        "commitDate" not in item["param_name"] for item in result
    )


@allure.feature("测试用例生成器")
@allure.story("处理参数到映射")
@allure.title("测试常量参数不参与参数化")
def test_normalize_params_excludes_constant_params():
    constant_params = {"header": "1", "isDisSelfStoreOrder": "0"}
    requests_params = [
        {"header": "1", "isDisSelfStoreOrder": "0", "keyword": "A"},
        {"header": "1", "isDisSelfStoreOrder": "0", "keyword": "B"},
        {"header": "1", "isDisSelfStoreOrder": "0", "keyword": "C"},
    ]
    result = normalize_params_for_parametrization(
        requests_params, constant_params=constant_params
    )
    # 只有 keyword 被参数化，header 和 isDisSelfStoreOrder 被排除
    assert len(result) == 1
    assert result[0]["param_name"] == "keyword"
    assert set(result[0]["keyword"]) == {"A", "B", "C"}


@allure.feature("测试用例生成器")
@allure.story("处理参数到映射")
@allure.title("测试 constant_params 为 None 时行为不变")
def test_normalize_params_without_constant_params():
    requests_params = [
        {"header": "1", "keyword": "A"},
        {"header": "1", "keyword": "B"},
    ]
    result = normalize_params_for_parametrization(requests_params)
    # 没有 constant_params 时，header 和 keyword 都参与参数化（可能组合为单条）
    all_param_names = [item["param_name"] for item in result]
    # 它们可能单独出现，也可能组合为 "header,keyword"
    combined = ",".join(sorted(all_param_names))
    assert "header" in combined
    assert "keyword" in combined


# ==================== 从URL提取服务包名测试 ====================


@allure.feature("测试用例生成器")
@allure.story("从URL提取服务包名")
@allure.title("测试从URL中提取服务包名")
def test_extract_service_package_from_url(monkeypatch):
    APIConfig.get_config("SERVICE_MAPPING")
    config = APIConfig._config
    assert config is not None
    new_mapping = {"foo": "foo_service_package", "bar": "bar_service_package"}
    monkeypatch.setitem(config, "SERVICE_MAPPING", new_mapping)
    monkeypatch.setattr(
        APIConfig, "_service_mapping_lower", {k.lower(): v for k, v in new_mapping.items()}
    )

    assert APIConfig.determine_service_package("/foo/api/list") == "foo_service_package"
    assert APIConfig.determine_service_package("/bar/123/info") == "bar_service_package"
    assert APIConfig.determine_service_package("") == "apis"


# ==================== 提取参数备注测试 ====================


@allure.feature("测试用例生成器")
@allure.story("提取参数备注")
@allure.title("测试从API文件中提取参数备注")
def test_parse_api_file_param_remarks(tmp_path):
    test_content = '''
# coding:utf-8

data = {
    "username": "test", # 用户名
    "password": "123456" # 密码
}

def user_login(data=data, token=token):
    """
    用户登录
    /user/login
    """
    url = "/user/login"
    headers = {"Authorization": f"bearer {token}"}
    return client.post(url=url, headers=headers, json=data)
'''

    api_file = tmp_path / "test_api.py"
    api_file.write_text(test_content, encoding="utf-8")

    # 行内 # 备注曾由 parse_api_file 从 .py 反解，现改由 .api.json 元数据提供
    _write_api_sidecar(
        api_file,
        url="/user/login",
        description="用户登录",
        data={"username": "test", "password": "123456"},
        param_remarks={"username": "用户名", "password": "密码"},
    )

    result = parse_api_file(str(api_file))
    remarks = result.param_remarks
    assert remarks.get("username") == "用户名"
    assert remarks.get("password") == "密码"


# ==================== 匹配API文件测试 ====================


@allure.feature("测试用例生成器")
@allure.story("匹配API文件")
@allure.title("测试根据HAR文件匹配API文件")
def test_match_api_files_for_har(tmp_path, write_har):

    har_file = write_har([_make_har_entry("/api/user/login", "POST")])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_login.py"
    api_file.write_text(_USER_LOGIN_PY, encoding="utf-8")

    # URL 匹配依赖 .api.json 元数据（缺元数据的候选文件会被 find_matching_api_file 跳过）
    _write_api_sidecar(api_file, url="/api/user/login", description="用户登录")

    generator = TestCaseGenerator(api_dir=str(api_dir), base_urls=[])
    api_files = asyncio.run(generator.match_api_files_for_har(str(har_file)))

    assert len(api_files) == 1
    assert "user_login.py" in api_files[0]


@allure.feature("测试用例生成器")
@allure.story("匹配API文件-无匹配")
@allure.title("测试HAR文件没有匹配的API文件")
def test_match_api_files_for_har_no_match(tmp_path, write_har):

    har_file = write_har([_make_har_entry("https://example.com/api/nonexistent", time_ms=50)])

    api_dir = tmp_path / "apis"
    api_dir.mkdir()

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_files = asyncio.run(generator.match_api_files_for_har(str(har_file)))

    assert len(api_files) == 0


# ==================== 生成测试用例内容测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("测试生成场景测试用例内容")
def test_generate_scenario_test_content(tmp_path, write_har):

    har_file = write_har([
        _make_har_entry(
            "/api/user/login", "POST",
            headers=[{"name": "Content-Type", "value": "application/json"}],
            post_data={"mimeType": "application/json", "text": "{}"},
        ),
        _make_har_entry("/api/user/info", "GET"),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_login.py"
    api_file.write_text(_USER_LOGIN_PY, encoding="utf-8")

    _write_api_sidecar(api_file, url="/api/user/login", description="用户登录")

    info_file = api_dir / "user_info.py"
    info_file.write_text(
        '''
def user_info(data=data, token=token):
    """
    用户信息
    /api/user/info
    """
    url = "/api/user/info"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(info_file, url="/api/user/info", description="用户信息")

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=str(har_file),
        api_files=[str(api_file), str(info_file)],
        task_id="test_task",
        target_api_file=str(api_file),
    )

    assert content is not None
    assert "test_user_login" in content
    assert "user_login" in content
    assert "allure" in content
    # 多接口场景：每个步骤接口都渲染为一个 story，主接口置首
    assert "@allure.story('/api/user/login', '/api/user/info')" in content


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("测试场景模式时间对参数渲染为当天零点与明天零点动态表达式")
def test_generate_scenario_time_pair_dynamic_expr(tmp_path, write_har):
    # HAR 录制值含写死起止时间：生成物须替换为 datetime 动态表达式
    har_file = write_har([
        _make_har_entry(
            "/api/prmt/add", "POST",
            headers=[{"name": "Content-Type", "value": "application/json"}],
            post_data={"mimeType": "application/json", "text": json.dumps({
                "activityName": "活动A",
                "startTime": "2026-12-04 00:00:00",
                "endTime": "2026-12-05 00:00:00",
            })},
        ),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "prmt_add.py"
    api_file.write_text("", encoding="utf-8")
    _write_api_sidecar(
        api_file,
        url="/api/prmt/add",
        description="新增活动",
        data={"activityName": "", "startTime": "", "endTime": ""},
        time_pairs={"": {"start": "startTime", "end": "endTime", "format": "%Y-%m-%d"}},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=str(har_file),
        api_files=[str(api_file)],
        task_id="test_task",
        target_api_file=str(api_file),
    )

    assert content is not None
    # 动态取值与 list_query 一致内联 datetime 表达式，仅补充 datetime/timedelta 导入
    assert "from datetime import datetime, timedelta" in content
    assert "_today" not in content
    # test_data 初始化按内联表达式渲染，录制字面量不再写死
    assert "'startTime': datetime.now().date().strftime(\"%Y-%m-%d %H:%M:%S\")," in content
    assert (
        "'endTime': (datetime.now() + timedelta(days=1)).date().strftime(\"%Y-%m-%d %H:%M:%S\"),"
        in content
    )
    assert "2026-12-04 00:00:00" not in content
    assert "2026-12-05 00:00:00" not in content


@allure.feature("测试用例生成器")
@allure.story("场景时间动态取值")
@allure.title("测试时间对表达式生成按角色映射且非日期串或非用例级参数跳过")
def test_build_scenario_time_expressions():
    request_info = ParsedRequestInfo(
        url="/api/prmt/add",
        method="POST",
        post_data={
            "startTime": "2026-12-04 00:00:00",
            "endTime": "2026-12-05 00:00:00",
            "limitDate": "2026-11",
            "orderDate": 1796265000,  # 数值时间戳不参与动态化
            "notInPlan": "2026-12-01",
        },
    )
    api_info = APIFileInfo(
        function_name="prmt_add",
        time_pairs={
            "": {"start": "startTime", "end": "endTime", "format": "%Y-%m-%d"},
            "limit": {"start": "limitStart", "end": "limitEnd", "format": "%Y-%m"},
        },
    )
    plan = ScenarioValuePlan()
    plan.test_data_values = {
        "startTime": "2026-12-04 00:00:00",
        "endTime": "2026-12-05 00:00:00",
    }

    exprs = build_scenario_time_expressions([("step_prmt_add", api_info, request_info)], plan)

    assert exprs == {
        "startTime": 'datetime.now().date().strftime("%Y-%m-%d %H:%M:%S")',
        "endTime": '(datetime.now() + timedelta(days=1)).date().strftime("%Y-%m-%d %H:%M:%S")',
    }


@allure.feature("测试用例生成器")
@allure.story("场景时间动态取值")
@allure.title("测试无时间对或录制值非日期串时不生成表达式")
def test_build_scenario_time_expressions_skip_non_datetime():
    request_info = ParsedRequestInfo(
        url="/api/prmt/add",
        method="POST",
        post_data={"startTime": "", "endTime": ""},
    )
    api_info = APIFileInfo(
        function_name="prmt_add",
        time_pairs={"": {"start": "startTime", "end": "endTime", "format": "%Y-%m-%d"}},
    )
    plan = ScenarioValuePlan()
    plan.test_data_values = {"startTime": "", "endTime": ""}

    exprs = build_scenario_time_expressions([("step_prmt_add", api_info, request_info)], plan)

    assert exprs == {}


@allure.feature("测试用例生成器")
@allure.story("场景编号动态取值")
@allure.title("测试新增类接口编号参数生成时间戳表达式且各类非编号值跳过")
def test_build_scenario_number_expressions():
    request_info = ParsedRequestInfo(
        url="/api/prmt/add",
        method="POST",
        post_data={
            "activityNumber": "2026001",
            "serialNo": "12345678",  # 备注为编码不是编号：不命中
            "couponId": "1270722876147920125",  # id 非录入编号：不命中
            "shortNumber": "123",  # 纯数字但不足 4 位：不命中
            "letterNumber": "ww061605",  # 含字母：不命中
            "notInPlanNumber": "9999",  # 不在用例级 test_data：不命中
        },
    )
    api_info = APIFileInfo(
        function_name="prmt_add",
        param_remarks={
            "activityNumber": "活动编号",
            "serialNo": "主产品编码",
            "couponId": "优惠券id",
            "shortNumber": "活动编号",
            "letterNumber": "活动编号",
            "notInPlanNumber": "活动编号",
        },
    )
    plan = ScenarioValuePlan()
    plan.test_data_values = {
        "activityNumber": "2026001",
        "serialNo": "12345678",
        "couponId": "1270722876147920125",
        "shortNumber": "123",
        "letterNumber": "ww061605",
    }

    exprs = build_scenario_number_expressions([("step_prmt_add", api_info, request_info)], plan)

    assert exprs == {"activityNumber": 'datetime.now().strftime("%Y%m%d%H%M%S")'}


@allure.feature("测试用例生成器")
@allure.story("场景编号动态取值")
@allure.title("测试非新增类接口的编号参数不动态化")
def test_build_scenario_number_expressions_skip_non_create_api():
    # 分页查询接口的编号是已有实体标识，动态化会查不到数据
    request_info = ParsedRequestInfo(
        url="/api/prmt/shoppedGift/page",
        method="GET",
        query_params={"activityNumber": "2026001"},
    )
    api_info = APIFileInfo(
        function_name="prmt_shoppedGift_page",
        param_remarks={"activityNumber": "活动编号"},
    )
    plan = ScenarioValuePlan()
    plan.test_data_values = {"activityNumber": "2026001"}

    exprs = build_scenario_number_expressions([("step_page", api_info, request_info)], plan)

    assert exprs == {}


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("测试新增类接口编号参数渲染为时间戳动态表达式")
def test_generate_scenario_number_timestamp_expr(tmp_path, write_har):
    # 服务端要求新建实体编号唯一：录制值须替换为运行日时间戳（备注为编码的不动）
    har_file = write_har([
        _make_har_entry(
            "/api/prmt/add", "POST",
            headers=[{"name": "Content-Type", "value": "application/json"}],
            post_data={"mimeType": "application/json", "text": json.dumps({
                "activityName": "活动A",
                "activityNumber": "2026001",
                "serialNo": "12345678",
            })},
        ),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "prmt_add.py"
    api_file.write_text("", encoding="utf-8")
    _write_api_sidecar(
        api_file,
        url="/api/prmt/add",
        description="新增活动",
        data={"activityName": "", "activityNumber": "", "serialNo": ""},
        param_remarks={"activityNumber": "活动编号", "serialNo": "主产品编码"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=str(har_file),
        api_files=[str(api_file)],
        task_id="test_task",
        target_api_file=str(api_file),
    )

    assert content is not None
    assert "from datetime import datetime, timedelta" in content
    assert "'activityNumber': datetime.now().strftime(\"%Y%m%d%H%M%S\")," in content
    # 备注为编码的实体编号与录制值照旧
    assert "'serialNo': \"12345678\"," in content
    assert "2026001" not in content


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("HAR 请求未匹配到 API 文件时告警并跳过步骤")
def test_generate_scenario_warns_unmatched_request(tmp_path, write_har, caplog):
    # 缺 API 文件（或缺同名 .api.json）的请求会被跳过，但必须留下 WARNING，避免静默丢步骤
    har_file = write_har([
        _make_har_entry(
            "/api/user/login", "POST",
            headers=[{"name": "Content-Type", "value": "application/json"}],
            post_data={"mimeType": "application/json", "text": "{}"},
        ),
        _make_har_entry("/api/user/notExported", "GET"),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_login.py"
    api_file.write_text(_USER_LOGIN_PY, encoding="utf-8")

    _write_api_sidecar(api_file, url="/api/user/login", description="用户登录")

    generator = TestCaseGenerator(api_dir=str(api_dir))
    with caplog.at_level(logging.WARNING, logger="har2pytest"):
        content = generator.generate_scenario_test_content(
            har_file_path=str(har_file),
            api_files=[str(api_file)],
            task_id="test_task",
            target_api_file=str(api_file),
        )

    assert content is not None
    assert "step_user_login" in content
    assert "step_user_notExported" not in content
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("/api/user/notExported" in msg for msg in warnings)


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("测试场景模式生成类级别 headers 属性")
def test_generate_scenario_test_content_with_headers(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "file_upload.py"
    api_file.write_text(
        '''
import os

files = {
    "file": "(binary)",
}

headers = {
    "authorization": f"bearer {os.environ['token']}",
    "GW-Client": "test",
}
def file_upload(files=files, headers=headers):
    """
    文件上传
    /api/upload
    """
    url = "/api/upload"
    return client.post(url=url, headers=headers, data=files)
''',
        encoding="utf-8",
    )

    # 模块级 files/headers 的值现取自 .api.json 元数据（含 f-string 源码片段，
    # 与生成器写入元数据的快照一致），而非解析上面的 .py 模块级赋值
    _write_api_sidecar(
        api_file,
        url="/api/upload",
        description="文件上传",
        files={"file": "(binary)"},
        headers={
            "authorization": 'f"bearer {os.environ[\'token\']}"',
            "GW-Client": "test",
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=None,
        api_files=[str(api_file)],
        task_id=None,
        target_api_file=str(api_file),
    )

    assert content is not None
    # 类级别 headers 属性已生成
    assert "@property" in content
    assert "def headers(self):" in content
    # f-string 安全转换
    assert "os.environ.get('token', '')" in content
    assert '"GW-Client": "test",' in content
    # 步骤调用传 headers=self.headers
    assert "headers=self.headers" in content


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("测试文件上传渠道表单字段按取值来源渲染为 test_data 引用")
def test_generate_scenario_upload_files_reference_test_data(tmp_path, write_har):
    # HAR：multipart 上传请求，表单字段含 storageType/clientKey/actionUrl/file
    har_file = write_har([_make_har_entry(
        "/api/upload", "POST",
        headers=[{"name": "Content-Type", "value": "multipart/form-data; boundary=----x"}],
        post_data={
            "mimeType": "multipart/form-data; boundary=----x",
            "params": [
                {"name": "storageType", "value": "PublicCloud"},
                {"name": "clientKey", "value": "demo-client-key"},
                {"name": "actionUrl", "value": "//uc-test.example.com/api/upload"},
                {"name": "file", "value": "(binary)"},
            ],
        },
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "file_upload.py"
    api_file.write_text(_FILE_UPLOAD_PY, encoding="utf-8")

    _write_api_sidecar(
        api_file,
        url="/api/upload",
        description="文件上传",
        files={"file": "(binary)"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=str(har_file),
        api_files=[str(api_file)],
        task_id=None,
        target_api_file=str(api_file),
    )

    assert content is not None
    # files 字典内 test_data 来源字段渲染为引用表达式（与 data/params 渠道一致）
    assert "\"storageType\": test_data['storageType']," in content
    assert "\"clientKey\": test_data['clientKey']," in content
    assert "\"actionUrl\": test_data['actionUrl']," in content
    assert "\"file\": test_data['file']," in content
    # test_data 初始化含对应字面量值
    assert "'storageType': \"PublicCloud\"," in content
    assert "'actionUrl': \"//uc-test.example.com/api/upload\"," in content
    assert "'file': \"(binary)\"," in content


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试响应收集接口聚合为循环步骤并支持列表推导引用")
def test_generate_scenario_collect_upload_loop(tmp_path, write_har, monkeypatch):
    # 配置 COLLECT_RESPONSE_APIS 后：多次上传合并为一个带 file 形参的步骤函数，
    # 响应片段 append 进 test_data 收集列表，后续参数以列表推导引用
    monkeypatch.setattr(
        APIConfig, "COLLECT_RESPONSE_APIS",
        classmethod(lambda cls: [{"url": "/api/upload", "collect_key": "storage_upload"}]),
    )
    upload_resp = json.dumps({
        "success": True,
        "datas": {"fileUrlKey": "https://test.example/center-order/1.jpg"},
    }, ensure_ascii=False)
    har_file = write_har([
        _make_har_entry(
            "/api/upload", "POST",
            headers=[{"name": "Content-Type", "value": "multipart/form-data; boundary=----x"}],
            post_data={
                "mimeType": "multipart/form-data; boundary=----x",
                "params": [
                    {"name": "storageType", "value": "PublicCloud"},
                    {"name": "clientKey", "value": "demo-client-key"},
                    {"name": "file", "value": "(binary)"},
                ],
            },
            response_text=upload_resp,
        )
        for _ in range(3)
    ] + [
        _make_har_entry(
            "/api/check", "POST",
            headers=[{"name": "Content-Type", "value": "application/json"}],
            post_data={
                "mimeType": "application/json",
                "text": json.dumps({
                    "attachmentUrlList": [
                        "https://test.example/center-order/1.jpg",
                    ] * 3,
                }, ensure_ascii=False),
            },
            response_text=json.dumps({"code": 200, "data": {"success": True}}, ensure_ascii=False),
        ),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    upload_api = api_dir / "file_upload.py"
    upload_api.write_text(_FILE_UPLOAD_PY, encoding="utf-8")
    _write_api_sidecar(
        upload_api,
        url="/api/upload",
        description="文件上传",
        files={"file": "(binary)"},
    )

    check_api = api_dir / "check.py"
    check_api.write_text(
        '''
def check(data=data, headers=headers):
    """
    提交检查
    /api/check
    """
    url = "/api/check"
    return client.post(url=url, headers=headers, json=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        check_api,
        url="/api/check",
        description="提交检查",
        data={"attachmentUrlList": []},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), async_mode=True)
    content = generator.generate_scenario_test_content(
        har_file_path=str(har_file),
        api_files=[str(upload_api), str(check_api)],
        task_id=None,
        target_api_file=str(check_api),
    )

    assert content is not None
    # 多次上传合并为一个带循环形参的步骤函数
    assert content.count("async def step_file_upload") == 1
    assert "async def step_file_upload(file):" in content
    assert "\"file\": file," in content
    # 响应片段追加进收集列表（upload 响应无 code 字段，不生成 code 断言）
    assert "test_data['storage_upload'].append(data['datas'])" in content
    # 执行段以 for 循环逐文件调用
    assert "for file in test_data['files']:" in content
    assert "await step_file_upload(file)" in content
    # test_data 初始化含收集列表与文件值列表（数量与调用次数一致）
    assert "'storage_upload': []," in content
    assert "'files': [\"(binary)\", \"(binary)\", \"(binary)\"]," in content
    # 后续参数以列表推导引用收集列表
    assert "\"attachmentUrlList\": [i['fileUrlKey'] for i in test_data['storage_upload']]," in content


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试生成场景测试用例")
def test_generate_scenario_testcase(tmp_path, write_har):

    har_file = write_har([_make_har_entry(
        "/api/user/login", "POST",
        headers=[{"name": "Content-Type", "value": "application/json"}],
        post_data={"mimeType": "application/json", "text": "{}"},
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_login.py"
    api_file.write_text(_USER_LOGIN_PY, encoding="utf-8")

    _write_api_sidecar(api_file, url="/api/user/login", description="用户登录")

    output_dir = tmp_path / "output"

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    result = asyncio.run(
        generator.generate_scenario_testcase(
            har_file_path=str(har_file), target_url="/api/user/login", task_id="test_task"
        )
    )

    assert result is not None
    assert "test_user_login.py" in result
    assert os.path.exists(result)


@allure.feature("测试用例生成器")
@allure.story("提取参数备注-文件不存在")
@allure.title("测试从不存在的API文件提取参数备注")
def test_parse_api_file_param_remarks_not_found():
    # 新语义：无 <module>.api.json 元数据直接抛 ValueError（不再回退解析 .py）
    with pytest.raises(ValueError, match="缺少 API 元数据"):
        parse_api_file("nonexistent.py")


@allure.feature("测试用例生成器")
@allure.story("提取参数备注-无效内容")
@allure.title("测试从无效内容的API文件提取参数备注")
def test_parse_api_file_param_remarks_invalid(tmp_path):
    test_content = """
# coding:utf-8

def test_func():
    pass
"""
    api_file = tmp_path / "invalid_api.py"
    api_file.write_text(test_content, encoding="utf-8")

    # .py 内容不再被解析；元数据仅给必需字段 url，param_remarks 保持为空
    _write_api_sidecar(api_file, url="/invalid/api")

    result = parse_api_file(str(api_file))
    remarks = result.param_remarks
    assert remarks == {}


@allure.feature("测试用例生成器")
@allure.story("获取清理后的函数名")
@allure.title("测试获取清理后的函数名")
def test_parse_api_file_function_name_clean(tmp_path):
    test_content = '''
# coding:utf-8

def user_login(data=data, token=token):
    """
    用户登录
    /user/login
    """
    url = "/user/login"
    headers = {"Authorization": f"bearer {token}"}
    return client.post(url=url, headers=headers, json=data)
'''

    api_file = tmp_path / "user_login.py"
    api_file.write_text(test_content, encoding="utf-8")

    _write_api_sidecar(api_file, url="/user/login", description="用户登录")

    result = parse_api_file(str(api_file))
    assert result.function_name == "user_login"


@allure.feature("测试用例生成器")
@allure.story("获取清理后的函数名-无函数名")
@allure.title("测试从无函数名的文件获取清理后的函数名")
def test_parse_api_file_function_name_no_function(tmp_path):
    test_content = """
# coding:utf-8

data = {
    "username": "test"
}
"""

    api_file = tmp_path / "test_no_func.py"
    api_file.write_text(test_content, encoding="utf-8")

    _write_api_sidecar(api_file, url="/no/func")

    result = parse_api_file(str(api_file))
    assert result.function_name == "test_no_func"


@allure.feature("测试用例生成器")
@allure.story("获取Headers字符串-直接使用parse_api_file")
@allure.title("测试使用parse_api_file获取Headers")
def test_parse_api_file_headers(tmp_path):
    test_content = '''
# coding:utf-8

headers = {
    "custom-header": "custom-value"
}

def test_api(headers=headers):
    """
    测试接口
    /test/api
    """
    url = "/test/api"
    return client.get(url=url, headers=headers)
'''

    api_file = tmp_path / "test_api.py"
    api_file.write_text(test_content, encoding="utf-8")

    # 模块级 headers 的值现取自 .api.json 元数据，而非解析上面的 .py
    _write_api_sidecar(
        api_file,
        url="/test/api",
        description="测试接口",
        headers={"custom-header": "custom-value"},
    )

    result = parse_api_file(str(api_file))
    headers = result.headers
    assert "custom-header" in headers


# ==================== parse_state_values 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("解析状态值")
@allure.title("测试解析状态值")
@pytest.mark.parametrize("remark,expected", [
    ("状态 -1：已驳回 0：待审核（默认）1：审核通过", [-1, 0, 1]),
    ("状态(1待审核2待开始3进行中4已结束5已驳回6草稿)", [1, 2, 3, 4, 5, 6]),
    ("普通备注", []),
    ("", []),
    ("Status: 0:Disabled 1:Enabled", [0, 1]),
    ("审核状态 1待审核 2审核通过 3已驳回 4已完成 5已撤销 6完成待受理 7撤销待受理", [1, 2, 3, 4, 5, 6, 7]),
    ("1、商城运营后台平台,2、店铺运营平台或者app服务中心平台", [1, 2]),
    ("排序方式，1.产品编码,2.按当前库存,3.按押货价合计", [1, 2, 3]),
    # 模式 6：嵌在中文中的单个数字（无分隔符）
    ("转赠方式1指定用户2扫码领取3转发领取", [1, 2, 3]),
    # 误匹配防护：多位数、字母后数字
    ("手机号13812345678", []),
    ("支持H5、APP", []),
    # 误匹配防护：括号内散文中粘连在单词里的数字（如 base64）不是枚举值
    ("请求参数(base64转码后的path)", []),
    ("内容(base64编码)", []),
    # 误匹配防护：散文中引用其他参数取值的单个数字（后跟标点/英文）不是枚举值
    ("标题，当生成短链类型为2.shortLink时可传(非必填)", []),
    # 正向：括号内枚举与中文夹数字仍正常解析
    ("状态(1:正常 0:禁用)", [1, 0]),
    ("短链类型：1.schema 2.shortLink 3.UrlLink 不传默认为1", [1, 2, 3]),
    # 正向：纯大写 token 顿号/逗号列表（≥2 分隔命中 + 末尾 token 补全）
    ("演示平台 APP 、PC、DEMO_PROGRAM", ["APP", "PC", "DEMO_PROGRAM"]),
    ("演示支付类型,PC、H5、APP等", ["PC", "H5", "APP"]),
    ("演示产品，示例（AG,WP1022,LAM007）", ["AG", "WP1022", "LAM007"]),
    # 正向：混排分隔符尾项（顿号后“数字+空白+中文”）与标点模式合并取数
    ("演示购买类型 10、演示加购 20、演示立即购买、30 演示提交订单", [10, 20, 30]),
    # 防回归：模式0 空命中时伴生合并不得阻断括号/单数字兜底（首项不丢）
    ("演示冻结 0 否，1 是", [0, 1]),
    ("状态(1 演示甲， 2 演示乙)", [1, 2]),
    ("演示类型：1 演示甲、2 演示乙、3 演示丙", [1, 2, 3]),
    # 防回归：str_list 不得劫持斜杠编号形态与中文/词字符粘连 token
    ("演示客户端：1/PC，2/APP，3/小程序；多个用英文逗号分隔", [1, 2, 3]),
    ("用户ID", []),
    ("时间线JSON", []),
    ("ID，主账号传演示ID，子账号传子演示ID", []),
    # 正向：点号编号与连字符尾项混排（位置序并集，箭头预检查不再早返阻断前项）
    ("演示来源：0. 演示甲；1. 演示乙;11-演示丙;12-演示丁", [0, 1, 11, 12]),
    # 正向：纯连字符列表（模式0 空命中时维持旧箭头早返语义）
    ("演示状态 1-演示甲 2-演示乙 3-演示丙", [1, 2, 3]),
    # 正向：箭头与冒号混排按备注位置序取并集
    ("演示开关 1->启用,0:禁用", [1, 0]),
    # 防回归：箭头描述内含冒号数字不得劫持枚举前项
    ("演示押货 1->1:3押货 2->85折押货", [1, 2]),
    # 防回归：枚举描述以版本号数字开头不得被守卫误杀（冒号/点号后跟数字守卫已否决）
    ("演示签约类型，1：2.0；2：3.0；3：4.0", [1, 2, 3, 4]),
    # 正向：数字与小写英文缩写无分隔符粘连的紧凑枚举（chain_int 分支）
    ("限制平台结果累加1app2pc4小程序", [1, 2, 4]),
    ("限制平台1app2pc4小程序", [1, 2, 4]),
    ("演示状态3d4e5f6结束", [3, 4, 5, 6]),
    # 防误匹配：词内数字（前有字母且无“数字+字母组”前缀）不是枚举值
    ("视频格式mp4文件", []),
    ("编码base64转码", []),
])
def test_parse_state_values(remark, expected):
    assert parse_state_values(remark) == expected


# ==================== _build_param_items_from_api 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("构建参数化项")
@allure.title("测试从API参数构建参数化项")
@pytest.mark.parametrize("api_params,param_values,is_batch,expected_len,expected_name", [
    # 无枚举值：keyword 用当前值作为默认值，进入参数化列表
    ({"keyword": "test", "pageNum": 1, "pageSize": 20}, {}, None, 1, "keyword"),
    # 无枚举值 + 空字符串 + 非 batch：被过滤
    ({"keyword": "", "pageNum": 1, "pageSize": 20}, {}, False, 0, None),
    # 无枚举值 + 空字符串 + batch：保留空字符串
    ({"keyword": "", "pageNum": 1, "pageSize": 20}, {}, True, 1, "keyword"),
    # 有枚举值：直接从 param_values 读取，不再解析备注
    ({"status": 1, "pageNum": 1}, {"status": [-1, 0, 1]}, None, 1, "status"),
    # 当前值为 list 的参数同样只登记参数名（枚举值由下游经 param_values 取用）
    ({"orderStatusList": [1, 2], "pageNum": 1}, {"orderStatusList": [1, 2]}, None, 1, "orderStatusList"),
    # 无枚举值 + 空 list + 非 batch：被过滤
    ({"orderStatusList": [], "pageNum": 1}, {}, False, 0, None),
    # 无枚举值 + 空 list + batch：保留空 list
    ({"orderStatusList": [], "pageNum": 1}, {}, True, 1, "orderStatusList"),
    # 分页参数过滤：param_values 中的分页参数被跳过
    ({"keyword": "test", "pageNum": 1, "pageSize": 20}, {"pageNum": [1, 2, 3]}, None, 1, "keyword"),
    # 混合：部分参数有枚举值，部分用默认值
    (
        {"status": 1, "keyword": "test", "pageNum": 1},
        {"status": [0, 1, 2]},
        None,
        2,
        "status",
    ),
])
def test_build_param_items_from_api(api_params, param_values, is_batch, expected_len, expected_name):
    kwargs = {"is_batch_mode": is_batch} if is_batch is not None else {}
    result = build_param_items_from_api(api_params, param_values, **kwargs)
    assert len(result) == expected_len
    if expected_name:
        assert result[0]["param_name"] == expected_name


# ==================== _get_all_api_files 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("获取所有API文件")
@allure.title("测试获取API文件列表")
def test_get_all_api_files(tmp_path):
    # 目录不存在
    generator = TestCaseGenerator(api_dir="nonexistent_dir")
    assert generator._get_all_api_files() == []

    # 目录存在
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    (api_dir / "user_login.py").write_text("# test", encoding="utf-8")
    (api_dir / "__init__.py").write_text("", encoding="utf-8")
    generator = TestCaseGenerator(api_dir=str(api_dir))
    result = generator._get_all_api_files()
    assert len(result) == 1
    assert "user_login.py" in result[0]


# ==================== _generate_test_case_imports 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成测试用例导入")
@allure.title("测试单函数导入")
@pytest.mark.parametrize("task_id,has_marker", [
    ("test_task", True),
    (None, False),
])
def test_generate_test_case_imports_single(task_id, has_marker):
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_case_imports(
        render_ctx, service_package="test_service", function_name="test_api", task_id=task_id
    )
    content = "\n".join(result)
    assert "import pytest" in content
    assert "import allure" in content
    assert "from apis.test_service import test_api" in content
    if has_marker:
        assert "@pytest.mark.test_task" in content


@allure.feature("测试用例生成器")
@allure.story("生成测试用例导入")
@allure.title("测试 list_query 模式自动添加 test_list_query 标记")
@pytest.mark.parametrize("task_id,expected_marks", [
    (None, ["@pytest.mark.test_list_query"]),
    ("test_aftersales", ["@pytest.mark.test_aftersales", "@pytest.mark.test_list_query"]),
])
def test_generate_test_case_imports_list_query_mark(task_id, expected_marks):
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_case_imports(
        render_ctx, service_package="test_service", function_name="test_api",
        task_id=task_id, is_list_query=True,
    )
    content = "\n".join(result)
    for mark in expected_marks:
        assert mark in content, f"缺少标记 {mark}"


@allure.feature("测试用例生成器")
@allure.story("生成测试用例导入")
@allure.title("测试非 list_query 模式不包含 test_list_query 标记")
def test_generate_test_case_imports_without_list_query():
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_case_imports(
        render_ctx, service_package="test_service", function_name="test_api",
        task_id="test_task", is_list_query=False,
    )
    content = "\n".join(result)
    assert "@pytest.mark.test_task" in content
    assert "@pytest.mark.test_list_query" not in content


@allure.feature("测试用例生成器")
@allure.story("生成测试用例导入")
@allure.title("测试多函数导入")
def test_generate_test_case_imports_multi(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file1 = api_dir / "user_login.py"
    api_file1.write_text(_USER_LOGIN_PY, encoding="utf-8")
    _write_api_sidecar(api_file1, url="/api/user/login", description="用户登录")

    api_file2 = api_dir / "user_info.py"
    api_file2.write_text(
        '''
def user_info(data=data, token=token):
    """
    用户信息
    /api/user/info
    """
    url = "/api/user/info"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(api_file2, url="/api/user/info", description="用户信息")

    render_ctx = build_render_ctx(False, str(api_dir))
    result = gen_test_case_imports(render_ctx, api_files=[str(api_file1), str(api_file2)])
    content = "\n".join(result)
    assert "user_login" in content
    assert "user_info" in content


# ==================== _generate_test_case_description 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成测试用例描述")
@allure.title("测试测试用例描述与 headers 属性生成")
@pytest.mark.parametrize("story_urls,feature_name,severity,kwargs,checks", [
    (["/api/user/login"], "test_service", None, {},
     ["has:Severity.NORMAL", "has:test_service", "has:/api/user/login", "has:class TestClass:",
      "nothas:@allure.description", "nothas:@property", "nothas:def headers(self):"]),
    (["/api/order/create"], "order_service", "CRITICAL", {},
     ["has:Severity.CRITICAL"]),
    (["/api/user/login"], "user_service", "NORMAL",
     {"api_description": "用户登录", "param_remarks": {"username": "会员账号", "password": "登录密码"}},
     ["has:@allure.description", "has:用户登录", "has:- 接口地址：/api/user/login",
      "has:- username：会员账号", "has:- password：登录密码", "has:class TestClass:"]),
    (["/api/order/list"], "order_service", None,
     {"api_headers": {"authorization": "bearer-token-value", "GW-Client": "test"}},
     ["has:@property", "has:def headers(self):",
      'has:"authorization": "bearer-token-value",',
      'has:"GW-Client": "test",']),
    (["/api/user/login", "/api/user/info", "/api/order/list"], "user_service", "NORMAL",
     {"api_description": "用户登录"},
     ["has:@allure.story('/api/user/login', '/api/user/info', '/api/order/list')",
      "has:- 接口地址：/api/user/login"]),
])
def test_generate_test_case_description(story_urls, feature_name, severity, kwargs, checks):
    render_ctx = build_render_ctx(False, "apis")
    call_args = {"severity": severity} if severity else {}
    call_args.update(kwargs)
    result = gen_test_case_description(render_ctx, story_urls, feature_name, **call_args)
    content = "\n".join(result)
    for check in checks:
        if check.startswith("has:"):
            assert check[4:] in content, f"Expected '{check[4:]}' in content"
        elif check.startswith("nothas:"):
            assert check[5:] not in content, f"Did not expect '{check[5:]}' in content"


# ==================== _generate_allure_description 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成 allure description")
@allure.title("测试 allure description 生成")
@pytest.mark.parametrize("api_url,api_desc,param_remarks,expected_has,expected_nothas", [
    ("/api/user/login", "用户登录", None, ["用户登录", "- 接口地址：/api/user/login"],
     ["主要参数说明"]),
    ("/api/order/create", "创建订单", {"productId": "产品ID", "quantity": "数量", "remark": ""},
     ["主要参数说明：", "- productId：产品ID", "- quantity：数量", "- remark：# TODO 请填写参数备注"],
     []),
    ("/api/test", "测试接口", None, [],
     ["主要参数说明"]),
])
def test_generate_allure_description(api_url, api_desc, param_remarks, expected_has, expected_nothas):
    result = gen_allure_description(api_url, api_description=api_desc, param_remarks=param_remarks)
    assert result.startswith('@allure.description("""')
    assert result.endswith('""")')
    for text in expected_has:
        assert text in result
    for text in expected_nothas:
        assert text not in result


# ==================== _generate_test_method_definition / assertions / _is_time_param 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成测试方法定义")
@allure.title("测试单/组合参数方法定义")
@pytest.mark.parametrize("param_name,is_combo,title_suffix,expected_in,expected_not_in", [
    ("keyword", False, "关键词", "keyword", None),
    ("startDate,endDate", True, "开始日期-结束日期", "startDate, endDate", None),
])
def test_generate_test_method_definition(param_name, is_combo, title_suffix, expected_in, expected_not_in):
    render_ctx = build_render_ctx(False, "apis")
    remarks = {"keyword": "关键词", "startDate": "开始日期", "endDate": "结束日期"}
    result = gen_test_method_definition(
        render_ctx, "列表查询", param_name, remarks, "api_func", 0, is_combo
    )
    content = "\n".join(result)
    assert expected_in in content
    assert "test_0_api_func" in content
    assert title_suffix in content


@allure.feature("测试用例生成器")
@allure.story("生成测试方法断言")
@allure.title("测试断言代码生成（含搜索条件验证分支）")
@pytest.mark.parametrize("func_name,param_var,param_name,should_have_search", [
    ("user_login", "data", None, False),
    ("order_list", "params", "orderNo", True),
    ("order_list", "params", "commitStartTime", False),
    ("order_list", "params", "startDate,endDate", False),
])
def test_generate_test_method_assertions(func_name, param_var, param_name, should_have_search):
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_method_assertions(render_ctx, func_name, param_var, param_name)
    content = "\n".join(result)
    assert f"{func_name}({param_var}={param_var}, headers=self.headers)" in content
    assert "assert r.status_code == 200" in content
    assert "r.json()" in content
    assert "assert data['code'] == 200" in content
    if should_have_search:
        assert "验证返回数据符合搜索条件" in content
        assert "items = extract_list_items(resp_data)" in content
    else:
        assert "验证返回数据符合搜索条件" not in content


@allure.feature("测试用例生成器")
@allure.story("时间类参数判断")
@allure.title("测试时间类参数识别")
@pytest.mark.parametrize("name,expected", [
    ("commitStartTime", True), ("endTime", True), ("getTimeStartTime", True), ("startTime", True),
    ("createDate", False), ("orderNo", False), ("pageNum", False), ("keyword", False),
    # start/end/begin 前缀 + 业务词 + time/date 后缀形态（子串关键字不命中，形态判定命中）
    ("startDemoAuditTime", True), ("endDemoSignTime", True), ("beginDemoCheckTime", True),
    ("end_demo_time", True), ("startDemoExportDate", True),
])
def test_is_time_param(name, expected):
    assert APIConfig.is_time_param(name) == expected


# ==================== _generate_step_function_name 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数名")
@allure.title("测试步骤函数名生成（含去重）")
def test_generate_step_function_name():
    name_counters = {}
    assert gen_step_function_name("user_login", name_counters) == "step_user_login"
    assert gen_step_function_name("user_login", name_counters) == "step_1_user_login"


# ==================== _generate_step_function_body 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试生成步骤函数体")
def test_generate_step_function_body_data(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "user_login.py"
    api_file.write_text(
        '''
data = {"username": "test", "password": "123456"}

def user_login(data=data, token=token):
    """
    用户登录
    /api/user/login
    """
    url = "/api/user/login"
    return client.post(url=url, json=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/api/user/login",
        description="用户登录",
        data={"username": "test", "password": "123456"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(generator.render_ctx, content, "user_login", api_info)
    result = "\n".join(content)
    assert "data =" in result
    assert "username" in result
    assert "user_login(data=data, headers=self.headers)" in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试生成params参数的步骤函数体")
def test_generate_step_function_body_params(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "user_list.py"
    api_file.write_text(
        '''
params = {"keyword": "test", "pageNum": 1}

def user_list(params=params, token=token):
    """
    用户列表
    /api/user/list
    """
    url = "/api/user/list"
    return client.get(url=url, params=params)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/api/user/list",
        description="用户列表",
        params={"keyword": "test", "pageNum": 1},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(generator.render_ctx, content, "user_list", api_info)
    result = "\n".join(content)
    assert "params =" in result
    assert "keyword" in result
    assert "user_list(params=params, headers=self.headers)" in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试无参数API的步骤函数体")
def test_generate_step_function_body_no_params(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "health_check.py"
    api_file.write_text(
        '''
def health_check(token=token):
    """
    健康检查
    /api/health
    """
    url = "/api/health"
    return client.get(url=url)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(api_file, url="/api/health", description="健康检查")

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(generator.render_ctx, content, "health_check", api_info)
    result = "\n".join(content)
    # 无参数时仍传 headers 覆盖模块级默认值
    assert "health_check(headers=self.headers)" in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试文件上传类型的步骤函数体")
def test_generate_step_function_body_files(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "upload.py"
    api_file.write_text(
        '''
files = {"file": "test.png"}

def upload(files=files, token=token):
    """
    文件上传
    /api/upload
    """
    url = "/api/upload"
    return client.post(url=url, files=files)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/api/upload",
        description="文件上传",
        files={"file": "test.png"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(generator.render_ctx, content, "upload", api_info)
    result = "\n".join(content)
    assert "files =" in result
    assert "upload(files=files, headers=self.headers)" in result


# ==================== _build_step_headers_arg 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("步骤 headers 差异处理")
@allure.title("测试步骤 headers 差异处理")
@pytest.mark.parametrize("class_headers,step_headers,expected_lines_count,expected_in,expected_not_in", [
    ({"channel": "pc", "authorization": 'f"bearer {os.environ[\'token\']}"'},
     {"channel": "pc", "authorization": 'f"bearer {os.environ[\'token\']}"'},
     0, "headers=self.headers", "**self.headers"),
    ({"channel": "pc", "GW-Client": "test"},
     {"channel": "pc", "GW-Client": "test", "content-type": "application/x-www-form-urlencoded; charset=UTF-8"},
     2, 'headers = {**self.headers, "content-type": "application/x-www-form-urlencoded; charset=UTF-8"}', None),
    ({},
     {"authorization": 'f"bearer {os.environ[\'token\']}"', "content-type": "application/json"},
     2, "os.environ.get('token', '')", "**self.headers"),
])
def test_build_step_headers_arg(class_headers, step_headers, expected_lines_count, expected_in, expected_not_in):
    lines, headers_arg = build_step_headers_arg(step_headers, class_headers)
    assert len(lines) == expected_lines_count
    header_output = "\n".join(lines)
    assert expected_in in (header_output if expected_in not in ("headers=self.headers",) else headers_arg)
    if expected_in == "headers=self.headers":
        assert headers_arg == "headers=self.headers"
    else:
        assert headers_arg == "headers=headers"
    if expected_not_in:
        assert expected_not_in not in header_output


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试步骤 API 带额外 content-type 时生成局部 headers")
def test_generate_step_function_body_headers_diff(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "form_post.py"
    api_file.write_text(
        '''
import os

data = {"id": "1"}

headers = {
    "channel": "pc",
    "authorization": f"bearer {os.environ['token']}",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
}
def form_post(data=data, headers=headers):
    """
    表单提交
    /api/form
    """
    url = "/api/form"
    return client.post(url=url, data=data, headers=headers)
''',
        encoding="utf-8",
    )
    # 模块级 data/headers 现取自 .api.json 元数据（headers 存 f-string 源码片段）
    _write_api_sidecar(
        api_file,
        url="/api/form",
        description="表单提交",
        data={"id": "1"},
        headers={
            "channel": "pc",
            "authorization": 'f"bearer {os.environ[\'token\']}"',
            "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    # 类级别 headers（目标 API）不含 content-type，作为参数传递
    gen_step_function_body(
        generator.render_ctx, content, "form_post", api_info, None,
        class_headers={"channel": "pc", "authorization": 'f"bearer {os.environ[\'token\']}"'},
    )
    result = "\n".join(content)
    # 差异项生成局部覆盖
    assert 'headers = {**self.headers, "content-type": "application/x-www-form-urlencoded; charset=UTF-8"}' in result
    assert "form_post(data=data, headers=headers)" in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试JSON数组请求体生成 data 字面量")
def test_generate_step_function_body_list_body(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "behavior_collect.py"
    api_file.write_text(
        '''
import os

data = [{"app_id": "uc-pc", "type": "view"}]

headers = {
    "channel": "pc",
    "authorization": f"bearer {os.environ['token']}",
}
def behavior_collect(data=data, headers=headers):
    """
    行为采集
    /isomer/datacollect/behaviorCollect
    """
    url = "/isomer/datacollect/behaviorCollect"
    return client.post(url=url, json=data, headers=headers)
''',
        encoding="utf-8",
    )
    # API 默认 data 为 JSON 数组：快照进 .api.json 元数据的 data 字段
    _write_api_sidecar(
        api_file,
        url="/isomer/datacollect/behaviorCollect",
        description="行为采集",
        data=[{"app_id": "uc-pc", "type": "view"}],
        headers={
            "channel": "pc",
            "authorization": 'f"bearer {os.environ[\'token\']}"',
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))

    # 场景1：HAR post_data 为 list，HAR 数组优先
    content = []
    gen_step_function_body(
        generator.render_ctx, content, "behavior_collect", api_info,
        ParsedRequestInfo(query_params={}, post_data=[{"app_id": "uc-pc", "type": "add_to_cart"}]),
    )
    result = "\n".join(content)
    assert "data = [{'app_id': 'uc-pc', 'type': 'add_to_cart'}]" in result or "data = [{\"app_id\": \"uc-pc\"" in result
    # 无类级别 headers 时生成完整 headers 字面量
    assert "behavior_collect(data=data, headers=headers) as r:" in result

    # 场景2：API 元数据 data 本身为 list，无 HAR 值时直接用 API 默认数组
    # （parse_api_file 只读 .api.json，无需重写 .py 或清理缓存）
    content = []
    gen_step_function_body(generator.render_ctx, content, "behavior_collect", api_info)
    result = "\n".join(content)
    assert "'type': 'view'" in result or '"type": "view"' in result
    assert "behavior_collect(data=data, headers=headers) as r:" in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试场景模式载荷键以HAR为准且剔除Swagger独有键")
def test_generate_step_function_body_scenario_har_keys_only(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_update.py"
    api_file.write_text(
        '''
def order_update(data=data):
    """
    修改订单
    /api/order/update
    """
    url = "/api/order/update"
    return client.post(url=url, json=data)
''',
        encoding="utf-8",
    )
    # api.json 声明了 HAR 未传的 attachmentUrlList 默认值
    _write_api_sidecar(
        api_file,
        url="/api/order/update",
        description="修改订单",
        data={"attachmentUrlList": [], "reason1": "", "returnNo": ""},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(
        generator.render_ctx, content, "order_update", api_info,
        ParsedRequestInfo(
            method="POST",
            query_params={},
            post_data={"reason1": "30天无因退货", "returnNo": "TSG01"},
        ),
    )
    result = "\n".join(content)
    # HAR 实际传参的键保留
    assert '"reason1"' in result
    assert '"returnNo"' in result
    # Swagger 声明但 HAR 未传的键不渲染
    assert "attachmentUrlList" not in result


@allure.feature("测试用例生成器")
@allure.story("生成步骤函数体")
@allure.title("测试场景模式API文件无参数声明时仍渲染HAR query参数")
def test_generate_step_function_body_scenario_har_query_no_api_params(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "reason_list.py"
    api_file.write_text(
        '''
def reason_list(params=params):
    """
    原因列表
    /sys/api/reasonList
    """
    url = "/sys/api/reasonList"
    return client.get(url=url, params=params)
''',
        encoding="utf-8",
    )
    # api.json 未声明 params/data（历史遗留元数据场景）
    _write_api_sidecar(api_file, url="/sys/api/reasonList", description="原因列表")

    generator = TestCaseGenerator(api_dir=str(api_dir))
    api_info = parse_api_file(str(api_file))
    content = []
    gen_step_function_body(
        generator.render_ctx, content, "reason_list", api_info,
        ParsedRequestInfo(method="GET", query_params={"returnType": "1"}, post_data={}),
    )
    result = "\n".join(content)
    assert "params =" in result
    assert '"returnType"' in result
    assert "reason_list(params=params, headers=self.headers)" in result


# ==================== _generate_parametrize_values 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成参数化值")
@allure.title("测试单参数值生成")
def test_generate_parametrize_values_single():
    result = gen_parametrize_values(["test", "value"], False)
    assert len(result) == 2
    assert '"test"' in result[0]


@allure.feature("测试用例生成器")
@allure.story("生成参数化值")
@allure.title("测试组合参数值生成")
def test_generate_parametrize_values_combo():
    result = gen_parametrize_values([["2026-01-01", "2026-01-31"]], True)
    assert len(result) == 1
    assert "2026-01-01" in result[0]
    assert "2026-01-31" in result[0]


# ==================== _generate_parametrize_decorator 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成参数化装饰器")
@allure.title("测试生成参数化装饰器")
def test_generate_parametrize_decorator():
    result = gen_parametrize_decorator("keyword", ["test1", "test2"], False)
    content = "\n".join(result)
    assert "@pytest.mark.parametrize" in content
    assert "keyword" in content
    assert "test1" in content
    assert "test2" in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化装饰器")
@allure.title("测试组合参数化装饰器逐组一行且末项带尾逗号")
def test_generate_parametrize_decorator_combo_multiline():
    result = gen_parametrize_decorator("auditStatus,demoTarget", [["1", 1], ["1", 2]], True)
    content = "\n".join(result)
    assert '"auditStatus, demoTarget"' in content
    # 每组值独占一行，末项尾逗号（magic trailing comma）防止 ruff format 压回一行
    assert '("1", 1),' in content
    assert '("1", 2),' in content
    assert content.splitlines()[-1].strip() == "])"
    # 单参数枚举列表保持紧凑形态：末项不带尾逗号
    single = gen_parametrize_decorator("keyword", ["test1", "test2"], False)
    assert not any(line.rstrip().endswith('"test2",') for line in single)


# ==================== _generate_test_method_body 测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成测试方法体")
@allure.title("测试生成测试方法体")
def test_generate_test_method_body():
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_method_body(render_ctx, "params", "keyword", {"pageNum": 1}, False)
    content = "\n".join(result)
    assert "params = {" in content
    assert '"keyword": keyword' in content
    assert '"pageNum": 1' in content


# ==================== normalize_params_for_parametrization 边缘测试 ====================


@allure.feature("测试用例生成器")
@allure.story("标准化参数化")
@allure.title("测试标准化参数化-全部分页参数退化为单条默认项")
def test_normalize_params_all_pagination(pagination_config):
    requests_params = [{"pageNum": 1, "pageSize": 20}, {"pageNum": 2, "pageSize": 20}]
    result = normalize_params_for_parametrization(requests_params)
    # 过滤分页参数后没有有效参数：退化为一条以 pageNum 为变量的默认参数化项
    assert len(result) == 1
    assert list(result[0]) == ["param_name", "pageNum", "other_params"]
    assert result[0]["param_name"] == "pageNum"
    assert result[0]["pageNum"] == [1, 2]
    assert result[0]["other_params"] == {"pageSize": 20}


@allure.feature("测试用例生成器")
@allure.story("标准化参数化")
@allure.title("测试标准化参数化-全常量参数不再退化为参数化项")
def test_normalize_params_all_constant_params_returns_empty():
    requests_params = [
        {"memberId": "123456789", "productCodes": ["TS001"], "source": 1, "type": 1},
    ]
    constant_params = {"memberId": "123456789", "productCodes": ["TS001"], "source": 1, "type": 1}
    result = normalize_params_for_parametrization(requests_params, constant_params)
    # 全部参数均为常量：退化兜底不应把常量选为参数化变量，返回空列表
    assert result == []


@allure.feature("测试用例生成器")
@allure.story("标准化参数化")
@allure.title("测试标准化参数化-常量加全分页参数退化为分页变量")
def test_normalize_params_constant_plus_pagination(pagination_config):
    requests_params = [
        {"memberId": "123456789", "pageNum": 1, "pageSize": 20},
        {"memberId": "123456789", "pageNum": 2, "pageSize": 20},
    ]
    result = normalize_params_for_parametrization(requests_params, {"memberId": "123456789"})
    # 常量排除后分页参数仍是首选变量，常量留在 other_params 作固定值
    assert len(result) == 1
    assert result[0]["param_name"] == "pageNum"
    assert result[0]["pageNum"] == [1, 2]
    assert result[0]["other_params"] == {"memberId": "123456789", "pageSize": 20}


@allure.feature("测试用例生成器")
@allure.story("API目录校验")
@allure.title("测试API文件不在api_dir下时报错提示而非生成非法import")
def test_api_file_outside_api_dir_reports_error(tmp_path, caplog):
    api_dir = tmp_path / "apis"
    other_dir = tmp_path / "store_apis" / "demo_store_application"
    other_dir.mkdir(parents=True)
    api_file = other_dir / "demo_store_invest.py"
    api_file.write_text("def demo_store_invest(data=data, headers=headers):\n    pass\n", encoding="utf-8")
    _write_api_sidecar(
        api_file,
        url="/demo_store/invest",
        description="充值",
        function_name="demo_store_invest",
        data={"amount": 0},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    assert generator._validate_api_dir(str(api_file)) is False
    with caplog.at_level(logging.ERROR):
        content = generator.generate_scenario_test_content(None, [str(api_file)], "t", str(api_file), None)
    assert content is None
    assert any("不在 --api-dir" in record.getMessage() for record in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.ERROR):
        result = asyncio.run(generator.generate_batch_testcases([str(other_dir)], overwrite=True, har_file_path=None))
    assert result["generated"] == 0
    assert result["failed"] == 1
    assert any("--api-dir" in record.getMessage() for record in caplog.records)
    # 多个文件只汇总一条错误，避免刷屏
    assert len([r for r in caplog.records if "--api-dir" in r.getMessage()]) == 1


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试备注含换行符时生成的用例仍合法")
def test_generate_parametrized_content_multiline_remark(tmp_path, monkeypatch):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "giftOrder_pageQuery.py"
    api_file.write_text(
        "def giftOrder_pageQuery(data=data, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/activityGift/giftOrder/pageQuery",
        description="分页查询礼物订单活动列表",
        function_name="giftOrder_pageQuery",
        data={"orderStatusList": [], "receiverName": ""},
        param_remarks={
            "orderStatusList": "订单状态集合（参考OrderStatus枚举）：\n1:待支付, 2:待发货",
            "receiverName": "收礼人姓名",
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    # 生成内容通过 validate_python 才会返回，None 说明仍是语法错误
    assert content is not None
    assert "@pytest.mark.test_list_query" in content
    assert "\n1:待支付" not in content
    for line in content.splitlines():
        assert not line.strip().startswith("1:待支付")


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试仅分页参数的列表接口生成单条参数化用例")
def test_generate_parametrized_content_pagination_only(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "cms_activity_getActivityList.py"
    api_file.write_text(
        "def cms_activity_getActivityList(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/cms/activity/getActivityList",
        description="活动列表",
        params={"pageNum": 1, "pageSize": 20},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    assert "@pytest.mark.test_list_query" in content
    # 分页参数从 api_params 取默认值，不再从 HAR 提取多值参数化
    assert '"pageNum"' in content
    assert '"pageSize":' in content
    # list_query_data 类属性带 dict[str, Any] 注解，test_0 收集可写入 str/int/float 响应值
    assert "list_query_data: dict[str, Any] = {" in content
    assert "from typing import Any" in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试test_0响应收集采用响应值优先覆盖逻辑")
def test_generate_parametrized_content_test0_response_priority(tmp_path, pagination_config):
    # 收集逻辑：响应值优先，首条记录的匹配值覆盖 list_query_data 已有值（含录制值）；
    # 同一参数只收集一次（collected 集合保证取首条记录而非末条）
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "mgmt_page_query.py"
    api_file.write_text(
        "def mgmt_page_query(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/page/query",
        description="分页查询",
        params={"activityNo": "", "pageNum": 1, "pageSize": 10},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # 收集逻辑收口到 pytest_utils.collect_list_query_data，产物只调用 + 导入；
    # 断言侧明细提取统一调用 extract_list_items（兼容 lists/list/records 等键名）
    assert "collect_list_query_data(data, self.__class__.list_query_data)" in content
    assert "from har2pytest.pytest_utils import collect_list_query_data, extract_list_items" in content
    assert "items = extract_list_items(resp_data)" in content
    # test_0 收集前断言响应列表非空：响应为空时收集不到参数值，后续查询
    # 用例空转无意义，直接失败暴露问题（而非静默跑通无效用例）
    assert 'assert extract_list_items(data.get("data")), "接口响应列表为空' in content
    # 收集完整性检查：所有参数都必须收集到值，否则该参数查询用例空转；
    # 恒空参数（如响应不回显的 from）报错暴露其无意义，手工删除该参数即可
    assert "assert not empty_keys" in content
    assert "empty_keys = [" in content
    # 旧“仅填空值”条件已移除（收集逻辑不再内联在产物中）
    assert "not self.list_query_data[param_name]" not in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试List后缀参数断言用列表期望值与单数字段匹配")
def test_generate_parametrized_content_list_suffix_assert(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_conversations.py"
    api_file.write_text(
        "def demo_conversations(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/demo-message/conversations",
        description="查询门店会话列表",
        params={"demoCodeList": [], "demoShop": "", "pageNum": 1, "pageSize": 10},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # List 后缀参数：期望值是列表（收集时包装），断言逐元素比较
    assert 'any(str(v) == str(x) for x in self.list_query_data["demoCodeList"])' in content
    # 字段匹配兼容去掉 list 后缀的响应字段名（demoCode ↔ demoCodeList，单数候选生成期预计算）
    assert (
        'k.lower() == "democodelist" or k.lower() == "democode"'
        in content
    )
    # 非 List 参数保持等值比较形态，不带单数回退条件
    assert 'str(v) == str(self.list_query_data["demoShop"])' in content
    assert 'k.lower() == "demoshop" or' not in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试 api.json field_map：收集与断言两侧对齐映射字段")
def test_generate_parametrized_content_field_map(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_sensitive_list.py"
    api_file.write_text(
        "def demo_sensitive_list(data=data, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/sensitive/list",
        description="敏感词列表",
        params={"like": "", "pageNum": 1, "pageSize": 10},
        field_map={"like": "invoiceSensitive"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # 收集侧：field_map 传入 collect_list_query_data（三级自动匹配落空时靠它对齐）
    assert "collect_list_query_data(data, self.__class__.list_query_data, field_map={'like': 'invoiceSensitive'})" in content
    # 断言侧：字段匹配在参数名之外追加映射字段名（无子串关系的响应字段也验证到）
    assert 'k.lower() == "like" or k.lower() == "invoicesensitive"' in content


@allure.feature("测试用例生成器")
@allure.story("生成测试方法断言")
@allure.title("测试 field_map 映射字段名注入断言字段匹配")
def test_generate_test_method_assertions_field_map():
    render_ctx = build_render_ctx(False, "apis")
    result = gen_test_method_assertions(
        render_ctx, "sensitive_list", "data", "like", field_map={"like": "invoiceSensitive"}
    )
    content = "\n".join(result)
    assert 'k.lower() == \'like\'' in content
    assert 'k.lower() == \'invoicesensitive\'' in content
    # 映射字段与参数名相同时不重复追加
    result_same = gen_test_method_assertions(
        render_ctx, "sensitive_list", "data", "keyword", field_map={"keyword": "keyword"}
    )
    content_same = "\n".join(result_same)
    assert content_same.count("k.lower() ==") == 1


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试复数s后缀数组参数：运行时直传列表、any断言与单数字段回退")
def test_generate_parametrized_content_plural_array_assert(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_return_audit.py"
    api_file.write_text(
        "def demo_return_audit(data=data, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/demo-return/auditGoodsList",
        description="退货验货列表",
        params={"companyCodes": [], "goodsStatus": "", "pageNum": 1, "pageSize": 10},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # 收集值已是列表（反向匹配 companyCode 包装），请求体直传不再包一层（嵌套数组致服务端 500）
    assert '"companyCodes": self.list_query_data["companyCodes"],' in content
    assert '[self.list_query_data["companyCodes"]]' not in content
    # 数组期望值逐元素比较，字段匹配回退单数 companyCode（响应无复数字段，否则死断言）
    assert 'any(str(v) == str(x) for x in self.list_query_data["companyCodes"])' in content
    assert 'k.lower() == "companycodes" or k.lower() == "companycode"' in content
    # 以 s 结尾的标量参数（goodsStatus）不被误判为数组：无 any 断言、无单数截断
    assert 'str(v) == str(self.list_query_data["goodsStatus"])' in content
    assert '"goodstatu"' not in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试枚举路径复数数组参数：[值]传参与单数响应字段匹配")
def test_generate_parametrized_content_enum_plural_array_assert(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_order_page.py"
    api_file.write_text(
        "def demo_order_page(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/demo-order/page",
        description="订单分页",
        params={"orderTypes": [], "pageNum": 1, "pageSize": 10},
        param_values={"orderTypes": [1, 2]},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # 枚举数组参数：parametrize 迭代标量，请求体包回单元素数组
    assert '@pytest.mark.parametrize("orderTypes", list_query_data["orderTypes"])' in content
    assert '"orderTypes": [orderTypes],' in content
    # 断言对标量变量等值比较，字段匹配回退单数 orderType
    assert "str(v) == str(orderTypes)" in content
    assert "k.lower() == 'ordertypes' or k.lower() == 'ordertype'" in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试数组参数名含时间关键字不被置空串：orderMonthList 保持 []")
def test_generate_parametrized_content_time_keyword_array_kept(tmp_path, pagination_config):
    # is_time_param 为关键字子串匹配，"ordermonth" 会命中 orderMonthList，
    # 修复后数组类型参数（默认值 []）在 test_0 与方法体 other_params 中
    # 均保持 [] 透传（置 "" 会造成服务端期待数组的类型错位）
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_review_page.py"
    api_file.write_text(
        "def demo_review_page(data=data, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/mgmt/demo-review/page",
        description="演示审批分页",
        params={
            "orderMonth": "",
            "orderMonthList": [],
            "orderNoList": [],
            "pageNum": 1,
            "pageSize": 10,
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    # 标量时间参数 orderMonth 置 ""（期望行为）；数组参数 orderMonthList 保持 []
    assert '"orderMonth": ""' in content
    assert '"orderMonthList": []' in content
    assert '"orderMonthList": ""' not in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试batch模式仅分页参数也生成参数化用例")
def test_generate_parametrized_content_pagination_only_batch(tmp_path, pagination_config):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "cms_advert_getAdvertList.py"
    api_file.write_text(
        "def cms_advert_getAdvertList(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/cms/advert/getAdvertList",
        description="广告列表",
        params={"pageNum": 1, "pageSize": 10},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    assert content is not None
    assert "@pytest.mark.test_list_query" in content
    # batch 模式下分页参数用固定值（pageNum=1, pageSize=10），不用 parametrize
    assert "list_query_data" in content
    assert '"pageNum": 1' in content
    assert '"pageSize": 10' in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试活跃时间对且无constant_params时正常生成组合方法")
def test_generate_parametrized_content_time_pair_without_constant_params(tmp_path):
    # 时间对 start 参数以 {"param_name": start_name} 追加到 param_items（无 other_params
    # 键），constant_params 为空时旧逻辑不填充 other_params，导致
    # gen_batch_parametrized_test_methods 抛 KeyError。修复后应无条件填充并生成
    # start+end 组合测试方法
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_pageQuery.py"
    api_file.write_text(
        "def order_pageQuery(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/order/pageQuery",
        description="订单分页查询",
        params={"pageNum": 1, "pageSize": 10, "startTime": "", "endTime": "", "orderStatus": ""},
        param_remarks={
            "startTime": "开始时间 yyyy-MM-dd",
            "endTime": "结束时间 yyyy-MM-dd",
            "orderStatus": "订单状态",
        },
        time_pairs={"queryTime": {"start": "startTime", "end": "endTime", "format": "yyyy-MM-dd"}},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # datetime 导入由 insert_datetime_import 注入
    assert "from datetime import datetime" in content
    # 时间对参数在 list_query_data 中用 datetime 动态计算
    assert 'datetime(datetime.now().year, 1, 1).strftime("yyyy-MM-dd")' in content
    assert 'datetime.now().strftime("yyyy-MM-dd")' in content
    # start+end 组合测试方法使用 list_query_data 运行时值
    assert '"startTime": self.list_query_data["startTime"]' in content
    assert '"endTime": self.list_query_data["endTime"]' in content
    # 其余参数（分页参数默认值）作为固定值传入组合方法
    assert '"pageNum": 1' in content
    assert '"pageSize": 10' in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试时间对全体成员并入 test_0 收集免疫参数")
def test_generate_parametrized_content_time_pair_collect_immunity(tmp_path, pagination_config):
    # demoOffTime/demoOnTime 这类普通时间对成员不命中 TIME_PARAMS 闸门，
    # 也不在 epoch_names 中；若只传 single_params + epoch_names 会漏掉它们，
    # 响应同名字段将覆盖 list_query_data 的 datetime 基线（如时间参数被覆盖
    # 为响应时间串或非日期文案），时间对组合用例发出错误值。生成侧须把
    # all_names（start∪end∪单参数）整体传入
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "demo_time_pair_page.py"
    api_file.write_text(
        "def demo_time_pair_page(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/demo/time-pair/page",
        description="演示时间对分页查询",
        params={
            "demoOffTime": "", "demoOffTimeEnd": "",
            "demoOnTime": "", "demoOnTimeEnd": "",
            "pageNum": 1, "pageSize": 10,
        },
        param_remarks={
            "demoOffTime": "演示时间起区",
            "demoOffTimeEnd": "演示时间止期",
            "demoOnTime": "演示另一时间起区",
            "demoOnTimeEnd": "演示另一时间止期",
        },
        time_pairs={
            "demoOffTime": {"start": "demoOffTime", "end": "demoOffTimeEnd", "format": "%Y-%m-%d"},
            "demoOnTime": {"start": "demoOnTime", "end": "demoOnTimeEnd", "format": "%Y-%m-%d"},
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # 时间对全体成员（含不命中 TIME_PARAMS 闸门的 demoOffTime/demoOnTime）
    # 均出现在 collect 调用的豁免名单中
    assert (
        "collect_list_query_data(data, self.__class__.list_query_data, "
        "['demoOffTime', 'demoOffTimeEnd', 'demoOnTime', 'demoOnTimeEnd'])"
    ) in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试HAR组合参数拆分为多参数参数化方法")
def test_generate_parametrized_content_combo_params(tmp_path):
    # 组合参数键（如 header,orderTypes）此前生成引用 list_query_data 中不存在的
    # 组合键的装饰器（pytest 收集期 KeyError）且参数未拆分。修复后应拆分为独立
    # 参数、使用静态参数化值列表、other_params 排除子参数避免重复键覆盖
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_list.py"
    api_file.write_text(
        "def order_list(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/order/list",
        description="订单列表",
        params={"pageNum": 1, "pageSize": 10, "header": "", "orderTypes": ""},
        har_param_values={"header,orderTypes": [[1, "a"], [2, "b"]]},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # 静态参数化值列表，不再引用 list_query_data 中不存在的组合键
    assert '@pytest.mark.parametrize("header, orderTypes", [' in content
    assert 'list_query_data["header,orderTypes"]' not in content
    # 组合参数拆分为独立测试方法参数
    assert "def test_1_order_list(self, header, orderTypes):" in content
    # 参数化值分别传入拆分后的键，且组合方法体中无重复键（默认值不覆盖参数化值）
    assert '"header": header,' in content
    assert '"orderTypes": orderTypes,' in content
    assert content.count('"header": header,') == 1
    assert content.count('"orderTypes": orderTypes,') == 1


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试单值HAR组合参数仍走参数化而非运行时取值")
def test_generate_parametrized_content_single_combo(tmp_path):
    # 单值组合参数（仅一组值）也保留参数化结构；否则会落入运行时取值路径
    # 引用 list_query_data 中不存在的组合键
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_list.py"
    api_file.write_text(
        "def order_list(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/order/list",
        description="订单列表",
        params={"pageNum": 1, "pageSize": 10, "header": "", "orderTypes": ""},
        har_param_values={"header,orderTypes": [[1, "a"]]},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    assert '@pytest.mark.parametrize("header, orderTypes", [' in content
    assert 'list_query_data["header,orderTypes"]' not in content
    assert "def test_1_order_list(self, header, orderTypes):" in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试 param_values 存在时忽略 har_param_values 进行参数化")
def test_generate_parametrized_content_param_values_priority(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_list.py"
    api_file.write_text(
        "def order_list(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/order/list",
        description="订单列表",
        params={"pageNum": 1, "pageSize": 10, "header": "", "orderTypes": ""},
        param_values={"orderTypes": [1, 2, 3]},
        har_param_values={"header,orderTypes": [[1, "a"], [2, "b"]]},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # Swagger 枚举生效：orderTypes 单参数参数化
    assert '@pytest.mark.parametrize("orderTypes", list_query_data["orderTypes"])' in content
    assert "def test_1_order_list(self, orderTypes):" in content
    # HAR 组合参数不混入参数化
    assert '"header, orderTypes"' not in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试 test_0 探测请求同样应用 constant_params 覆盖值")
def test_generate_parametrized_content_test0_constant_params(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_list.py"
    api_file.write_text(
        "def order_list(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/order/list",
        description="订单列表",
        params={"pageNum": 1, "pageSize": 10, "isDisSelfStoreOrder": None, "status": ""},
        param_values={"status": [0, 1]},
        constant_params={"pageNum": "1", "pageSize": "10", "isDisSelfStoreOrder": "0"},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # test_0 与参数化方法体取同一基准：constant_params 覆盖 Swagger 默认值
    # （isDisSelfStoreOrder 为字符串 "0"，分页参数为常量值 "1"/"10"）
    assert '"isDisSelfStoreOrder": "0"' in content
    assert '"pageNum": "1"' in content
    assert '"pageSize": "10"' in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试无 Swagger 时间参数 datetime 动态计算且方法体不限时间")
def test_generate_parametrized_content_no_swagger_time_params_dynamic(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "order_list.py"
    api_file.write_text(
        "def order_list(params=params, headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    # 无 Swagger：params 为空，api_params 回退 har_params；har_params 首条请求
    # 时间参数为抓包实际值（写死日期）；har_time_pairs 由 api 命令从 HAR 基线
    # 自行配对写入 api.json，测试生成时合并进 time_pairs 供 datetime 动态计算
    _write_api_sidecar(
        api_file,
        url="/order/list",
        description="订单列表",
        params={},
        har_params={
            "header": "1",
            "pageNum": "1",
            "pageSize": "10",
            "commitStartTime": "2026-06-01",
            "commitEndTime": "2026-06-30",
            "orderNo": "",
        },
        har_param_values={"orderNo": ["GH001"]},
        constant_params={"header": "1", "pageNum": "1", "pageSize": "10"},
        har_time_pairs={
            "commit": {"start": "commitStartTime", "end": "commitEndTime", "format": "%Y-%m-%d"},
        },
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")

    assert content is not None
    # datetime 导入注入（时间对活跃）
    assert "from datetime import datetime" in content
    # list_query_data 时间参数动态计算，不写死 HAR 实际值
    assert 'datetime(datetime.now().year, 1, 1).strftime("%Y-%m-%d")' in content
    assert 'datetime.now().strftime("%Y-%m-%d")' in content
    assert '"commitStartTime": "2026-06-01"' not in content
    # test_0/方法体时间参数统一 ""（不限时间），时间对组合方法引用动态值
    assert '"commitStartTime": ""' in content
    assert 'self.list_query_data["commitStartTime"]' in content


@allure.feature("测试用例生成器")
@allure.story("生成参数化测试内容")
@allure.title("测试batch模式 api_params 为空时显式回退场景模式")
def test_generate_parametrized_content_empty_api_params_batch(tmp_path):
    # batch 模式下 api_info.params 与 api_info.data 均为空时，应显式短路回退场景
    # 模式，而不是让下游方法对空 dict 做无意义遍历后才隐式回退
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "health_check.py"
    api_file.write_text(
        "def health_check(headers=headers):\n    pass\n",
        encoding="utf-8",
    )
    # params=None, data=None → api_params 构建后为空 dict
    _write_api_sidecar(
        api_file,
        url="/health",
        description="健康检查",
    )

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(tmp_path / "output"))
    # 无 HAR 文件 → api_params 为空时显式短路
    content = generator.generate_parametrized_test_content(str(api_file), "test_task")
    # 空 api_params 显式短路 → 返回 None，由调用方回退场景模式
    assert content is None


@allure.feature("测试用例生成器")
@allure.story("标准化参数化")
@allure.title("测试标准化参数-去重相同值")
def test_normalize_params_dedup():
    requests_params = [
        {"keyword": "test", "pageNum": 1},
        {"keyword": "test", "pageNum": 2},
        {"keyword": "test", "pageNum": 3},
    ]
    result = normalize_params_for_parametrization(requests_params)
    assert len(result) == 1
    assert len(result[0]["keyword"]) == 1
    assert result[0]["keyword"] == ["test"]


# ==================== generate_parametrized_list_testcases 边缘测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试HAR文件不存在")
def test_generate_parametrized_list_testcases_no_har():
    generator = TestCaseGenerator()
    result = asyncio.run(generator.generate_parametrized_list_testcases("nonexistent.har", "test"))
    assert result == []


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试HAR未匹配到API文件时返回空列表")
def test_generate_parametrized_list_testcases_no_match(tmp_path, write_har):
    # 有 .py 文件但缺同名 .api.json 元数据 → match_api_files_for_har 匹配为空 → 早退 []
    har_file = write_har([_make_har_entry("/api/user/login", "POST")])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    (api_dir / "user_login.py").write_text(_USER_LOGIN_PY, encoding="utf-8")

    generator = TestCaseGenerator(api_dir=str(api_dir), base_urls=[])
    result = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test"))
    assert result == []


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试 target_url 只生成匹配接口的用例")
def test_generate_parametrized_list_testcases_target_url_filter(tmp_path, write_har):
    # HAR 含两个接口的请求，target_url 只命中其一 → 只生成匹配接口的测试文件
    har_file = write_har([
        _make_har_entry("/api/user/login", "POST"),
        _make_har_entry("/api/user/info", "GET"),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    login_file = api_dir / "user_login.py"
    login_file.write_text(_USER_LOGIN_PY, encoding="utf-8")
    _write_api_sidecar(login_file, url="/api/user/login", description="用户登录")

    info_file = api_dir / "user_info.py"
    info_file.write_text(_USER_LOGIN_PY, encoding="utf-8")
    _write_api_sidecar(info_file, url="/api/user/info", description="用户信息")

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    result = asyncio.run(
        generator.generate_parametrized_list_testcases(
            str(har_file), "test", target_url="/api/user/login"
        )
    )

    assert len(result) == 1
    assert "test_user_login.py" in result[0]
    assert os.path.exists(result[0])


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试overwrite参数生成的用例包含HAR参数")
def test_generate_parametrized_list_testcases_overwrite(tmp_path, write_har):

    har_file = write_har([_make_har_entry(
        "https://example.com/api/user/list",
        headers=[{"name": "origin", "value": "https://example.com"}],
        query_string=[{"name": "keyword", "value": "test_value"}],
        time_ms=50,
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_list.py"
    api_file.write_text(
        '''
data = {"keyword": ""}

def user_list(data=data, token=token):
    """
    用户列表
    /api/user/list
    """
    url = "/api/user/list"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/api/user/list",
        description="用户列表",
        data={"keyword": ""},
    )

    output_dir = tmp_path / "output"

    # 第一次生成
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    result1 = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test"))
    assert len(result1) == 1

    # 不覆盖：文件已存在，跳过
    result2 = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test"))
    assert len(result2) == 0

    # 覆盖：强制重新生成
    result3 = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test", overwrite=True))
    assert len(result3) == 1


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试带keep标记的文件overwrite也不覆盖")
def test_generate_parametrized_list_testcases_keep_marker(tmp_path, write_har):
    har_file = write_har([_make_har_entry(
        "https://example.com/api/user/list",
        headers=[{"name": "origin", "value": "https://example.com"}],
        query_string=[{"name": "keyword", "value": "test_value"}],
        time_ms=50,
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    api_file = api_dir / "user_list.py"
    api_file.write_text(
        '''
data = {"keyword": ""}

def user_list(data=data, token=token):
    """
    用户列表
    /api/user/list
    """
    url = "/api/user/list"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/api/user/list",
        description="用户列表",
        data={"keyword": ""},
    )

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    result1 = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test"))
    assert len(result1) == 1

    # 人工校验后加保护标记，overwrite 也不覆盖且内容不变
    test_file = Path(result1[0])
    kept_content = f"{MANUAL_KEEP_MARKER} 人工校验通过\n" + test_file.read_text(encoding="utf-8")
    test_file.write_text(kept_content, encoding="utf-8")
    result2 = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test", overwrite=True))
    assert result2 == []
    assert test_file.read_text(encoding="utf-8") == kept_content


# ==================== generate_scenario_testcase 边缘测试 ====================


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试HAR文件不存在返回None")
def test_generate_scenario_testcase_no_har(tmp_path):
    # 与 parametrized 入口的早退 [] 对应，scenario 入口早退返回 None
    generator = TestCaseGenerator(api_dir=str(tmp_path / "apis"))
    result = asyncio.run(
        generator.generate_scenario_testcase("nonexistent.har", "/api/user/login", "test")
    )
    assert result is None


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试目标URL无匹配")
def test_generate_scenario_testcase_no_match(tmp_path, write_har):

    har_file = write_har([_make_har_entry("/api/user/login", "POST")])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    (api_dir / "user_login.py").write_text(_USER_LOGIN_PY, encoding="utf-8")

    generator = TestCaseGenerator(api_dir=str(api_dir), base_urls=[])
    result = asyncio.run(generator.generate_scenario_testcase(str(har_file), "/api/nonexistent", "test"))
    assert result is None


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试场景测试用例覆盖参数")
def test_generate_scenario_testcase_overwrite(tmp_path, write_har):

    har_file = write_har([_make_har_entry(
        "/api/user/login", "POST",
        headers=[{"name": "Content-Type", "value": "application/json"}],
        post_data={"mimeType": "application/json", "text": "{}"},
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    (api_dir / "user_login.py").write_text(_USER_LOGIN_PY, encoding="utf-8")
    _write_api_sidecar(api_dir / "user_login.py", url="/api/user/login", description="用户登录")

    output_dir = tmp_path / "output"

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    # 第一次生成
    result1 = asyncio.run(generator.generate_scenario_testcase(str(har_file), "/api/user/login", "test"))
    assert result1 is not None

    # 不覆盖：跳过
    result2 = asyncio.run(generator.generate_scenario_testcase(str(har_file), "/api/user/login", "test"))
    assert result2 is None

    # 覆盖：强制重新生成
    result3 = asyncio.run(
        generator.generate_scenario_testcase(str(har_file), "/api/user/login", "test", overwrite=True)
    )
    assert result3 is not None


@allure.feature("测试用例生成器")
@allure.story("生成场景测试用例")
@allure.title("测试场景用例带keep标记时overwrite也不覆盖")
def test_generate_scenario_testcase_keep_marker(tmp_path, write_har):
    har_file = write_har([_make_har_entry(
        "/api/user/login", "POST",
        headers=[{"name": "Content-Type", "value": "application/json"}],
        post_data={"mimeType": "application/json", "text": "{}"},
    )])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    (api_dir / "user_login.py").write_text(_USER_LOGIN_PY, encoding="utf-8")
    _write_api_sidecar(api_dir / "user_login.py", url="/api/user/login", description="用户登录")

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    result1 = asyncio.run(generator.generate_scenario_testcase(str(har_file), "/api/user/login", "test"))
    assert result1 is not None

    # 人工校验后加保护标记，overwrite 也不覆盖且内容不变
    test_file = Path(result1)
    kept_content = f"{MANUAL_KEEP_MARKER}\n" + test_file.read_text(encoding="utf-8")
    test_file.write_text(kept_content, encoding="utf-8")
    result2 = asyncio.run(
        generator.generate_scenario_testcase(str(har_file), "/api/user/login", "test", overwrite=True)
    )
    assert result2 is None
    assert test_file.read_text(encoding="utf-8") == kept_content


@allure.feature("测试用例生成器")
@allure.story("参数化多请求去重")
@allure.title("测试同URL多请求参数化不被去重")
def test_generate_parametrized_list_testcases_multi_request(tmp_path, write_har):
    # 创建3条同URL但不同参数的请求
    _origin = [{"name": "origin", "value": "https://example.com"}]
    har_file = write_har([
        _make_har_entry("https://example.com/api/user/list", headers=_origin, query_string=[{"name": "status", "value": "1"}], time_ms=50),
        _make_har_entry("https://example.com/api/user/list", headers=_origin, query_string=[{"name": "status", "value": "2"}], time_ms=60),
        _make_har_entry("https://example.com/api/user/list", headers=_origin, query_string=[{"name": "status", "value": "3"}], time_ms=70),
    ])

    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "user_list.py"
    api_file.write_text('''
# coding:utf-8

data = {
    "status": 1,  # 状态
}

def user_list(data=data, token=token):
    """
    用户列表
    /api/user/list
    """
    url = "/api/user/list"
    headers = {}
    return client.get(url=url, headers=headers, params=data)
''', encoding="utf-8")
    _write_api_sidecar(
        api_file,
        url="/api/user/list",
        description="用户列表",
        data={"status": 1},
        har_param_values={"status": ["1", "2", "3"]},
    )

    output_dir = tmp_path / "output"

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    generated_files = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test_task"))

    assert len(generated_files) == 1
    filepath = generated_files[0]

    # 验证生成内容包含参数化装饰器，且包含了3个不同的status值
    content = Path(filepath).read_text(encoding="utf-8")

    assert "pytest.mark.parametrize" in content
    assert "'status'" in content or '"status"' in content
    # 验证3个值都被参数化（而不是被去重为1个）
    assert '"1"' in content or "'1'" in content
    assert '"2"' in content or "'2'" in content
    assert '"3"' in content or "'3'" in content


@allure.feature("测试用例生成器")
@allure.story("批量生成测试用例")
@allure.title("测试批量生成中无参数接口且匹配列表关键词时fallback到场景测试")
def test_generate_batch_no_param_list_keyword_fallback(tmp_path, caplog):
    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)

    # API描述含'列表'关键词，但是接口无参数（只有headers）
    (api_dir / "common_DemoProduct.py").write_text(
        '''
import os

from har2pytest.client import client

headers = {
    "authorization": f"bearer {os.environ['token']}",
}


def common_DemoProduct(headers=headers):
    """
    获取商品发货信息列表
    /common/DemoProduct
    """

    url = "/common/DemoProduct"
    return client.get(url=url, headers=headers)
''',
        encoding="utf-8",
    )
    # 模块级 headers 现取自 .api.json 元数据；描述含“列表”用于模式决策
    _write_api_sidecar(
        api_dir / "common_DemoProduct.py",
        url="/common/DemoProduct",
        description="获取商品发货信息列表",
        headers={"authorization": 'f"bearer {os.environ[\'token\']}"'},
    )

    output_dir = tmp_path / "output"

    caplog.set_level(logging.INFO)
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(
        generator.generate_batch_testcases([str(api_dir)], task_id="test_task", overwrite=True, har_file_path=None)
    )

    # 应该成功生成，而不是失败
    assert result["total"] == 1
    assert result["generated"] == 1
    assert result["failed"] == 0
    assert len(result["generated_files"]) == 1
    # 文件应该存在
    assert os.path.exists(result["generated_files"][0])
    # 回退场景模式属正常路径：不得出现“没有有效的测试参数”之类的 WARNING
    noise = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "参数" in record.getMessage()
    ]
    assert noise == []
    # 同时确认日志确实被捕获（INFO 记录"跳过参数化模式"）
    assert any("跳过参数化模式" in record.getMessage() for record in caplog.records)


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch 已存在测试文件时计入 skipped")
def test_generate_batch_skipped_count(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    api_file = api_dir / "user_login.py"
    api_file.write_text(
        '''params = {"keyword": "test"}

def user_login(params=params):
    """
    用户登录
    /user/login
    """
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/user/login",
        description="用户登录",
        params={"keyword": "test"},
    )

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "test_user_login.py").write_text("# already exists", encoding="utf-8")

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(generator.generate_batch_testcases([str(api_file)], overwrite=False, har_file_path=None))

    assert result["total"] == 1
    assert result["skipped"] == 1
    assert result["generated"] == 0
    assert result["failed"] == 0


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch 带keep标记的文件overwrite也计入skipped")
def test_generate_batch_keep_marker_skipped(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    api_file = api_dir / "user_login.py"
    api_file.write_text(
        '''params = {"keyword": "test"}

def user_login(params=params):
    """
    用户登录
    /user/login
    """
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_file,
        url="/user/login",
        description="用户登录",
        params={"keyword": "test"},
    )

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    kept_content = f"{MANUAL_KEEP_MARKER} 人工校验通过\n# already exists"
    (output_dir / "test_user_login.py").write_text(kept_content, encoding="utf-8")

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(generator.generate_batch_testcases([str(api_file)], overwrite=True, har_file_path=None))

    assert result["total"] == 1
    assert result["skipped"] == 1
    assert result["generated"] == 0
    assert result["failed"] == 0
    assert (output_dir / "test_user_login.py").read_text(encoding="utf-8") == kept_content


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch --only-mode 按识别模式过滤")
@pytest.mark.parametrize(
    "only_mode,expected_gen",
    [
        ("list_query", "test_common_DemoProduct.py"),
        ("complex_scenario", "test_user_login.py"),
    ],
)
def test_generate_batch_only_mode_filter(tmp_path, only_mode, expected_gen):
    # 两个 API：描述含"列表"→parametrized；"用户登录"无列表关键字→scenario
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    (api_dir / "common_DemoProduct.py").write_text(
        '''
import os

from har2pytest.client import client

headers = {
    "authorization": f"test {os.environ['token']}",
}

params = {"keyword": "A"}


def common_DemoProduct(params=params, headers=headers):
    """
    获取商品发货信息列表
    /common/DemoProduct
    """

    url = "/common/DemoProduct"
    return client.get(url=url, headers=headers)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "common_DemoProduct.py",
        url="/common/DemoProduct",
        description="获取商品发货信息列表",
        headers={"authorization": 'f"test {os.environ[\'token\']}"'},
        params={"keyword": "A"},
    )
    (api_dir / "user_login.py").write_text(
        '''
import os

from har2pytest.client import client

headers = {
    "authorization": f"test {os.environ['token']}",
}


def user_login(headers=headers):
    """
    用户登录
    /user/login
    """

    url = "/user/login"
    return client.get(url=url, headers=headers)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "user_login.py",
        url="/user/login",
        description="用户登录",
        headers={"authorization": 'f"test {os.environ[\'token\']}"'},
        params={},
    )

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(
        generator.generate_batch_testcases(
            [str(api_dir)], task_id="test_task", overwrite=True, har_file_path=None, only_mode=only_mode
        )
    )

    assert result["total"] == 2
    assert result["generated"] == 1
    assert result["filtered"] == 1
    assert result["failed"] == 0
    assert [os.path.basename(f) for f in result["generated_files"]] == [expected_gen]


def _write_array_body_api(api_dir):
    """写一个描述含“列表”但请求体为 JSON 数组的 API（参数化产出必为空）。"""
    (api_dir / "common_DemoBatchList.py").write_text(
        '''
import os

from har2pytest.client import client

headers = {
    "authorization": f"test {os.environ['token']}",
}

data = [{"demoCode": ""}]


def common_DemoBatchList(data=data, headers=headers):
    """
    演示批量列表操作
    /common/DemoBatchList
    """

    url = "/common/DemoBatchList"
    return client.post(url=url, json=data, headers=headers)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "common_DemoBatchList.py",
        url="/common/DemoBatchList",
        description="演示批量列表操作",
        method="POST",
        headers={"authorization": 'f"test {os.environ[\'token\']}"'},
        params={},
        data=[{"demoCode": ""}],
    )


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch --only-mode 下参数化产出为空不回退场景形态")
def test_generate_batch_only_mode_no_fallback_on_empty_parametrized(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    _write_array_body_api(api_dir)

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(
        generator.generate_batch_testcases(
            [str(api_dir)], task_id="test_task", overwrite=True, har_file_path=None, only_mode="list_query"
        )
    )

    # 识别为 list_query 但数组请求体参数化产出为空：计跳过，不产出场景形态文件
    assert result["total"] == 1
    assert result["generated"] == 0
    assert result["skipped"] == 1
    assert result["filtered"] == 0
    assert result["failed"] == 0
    assert not os.path.exists(os.path.join(str(output_dir), "test_common_DemoBatchList.py"))


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch 无 --only-mode 时参数化产出为空仍回退场景形态")
def test_generate_batch_no_only_mode_fallback_preserved(tmp_path):
    api_dir = tmp_path / "apis"
    api_dir.mkdir()
    _write_array_body_api(api_dir)

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir))
    result = asyncio.run(
        generator.generate_batch_testcases(
            [str(api_dir)], task_id="test_task", overwrite=True, har_file_path=None
        )
    )

    # 不指定 only_mode：内容级回退保留，产出场景形态单请求用例
    assert result["generated"] == 1
    test_file = output_dir / "test_common_DemoBatchList.py"
    assert test_file.exists()
    content = test_file.read_text(encoding="utf-8")
    assert "test_data" in content
    assert "list_query_data" not in content


@allure.feature("测试用例生成器")
@allure.story("批量生成")
@allure.title("测试 batch 传入不存在路径时忽略并返回空统计")
def test_generate_batch_nonexistent_path(tmp_path, caplog):
    # 路径既非目录也非文件 → 告警后 continue，不计入 total
    caplog.set_level(logging.WARNING)
    generator = TestCaseGenerator(api_dir=str(tmp_path / "apis"), output_dir=str(tmp_path / "output"))
    result = asyncio.run(
        generator.generate_batch_testcases([str(tmp_path / "missing.py")], har_file_path=None)
    )
    assert result["total"] == 0
    assert result["generated"] == 0
    assert result["failed"] == 0
    assert any("路径不存在" in r.getMessage() for r in caplog.records)


@allure.feature("测试用例生成器")
@allure.story("生成参数化列表测试用例")
@allure.title("测试参数化模式下无参数时fallback到场景测试")
def test_generate_parametrized_list_no_param_fallback(tmp_path, write_har):
    har_file = write_har([_make_har_entry("/common/DemoProduct", time_ms=50)])

    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)

    (api_dir / "common_DemoProduct.py").write_text(
        '''
import os

from har2pytest.client import client

headers = {
    "authorization": f"test {os.environ['token']}",
}


def common_DemoProduct(headers=headers):
    """
    获取商品发货信息列表
    /common/DemoProduct
    """

    url = "/common/DemoProduct"
    return client.get(url=url, headers=headers)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "common_DemoProduct.py",
        url="/common/DemoProduct",
        description="获取商品发货信息列表",
        headers={"authorization": 'f"test {os.environ[\'token\']}"'},
    )

    output_dir = tmp_path / "output"

    generator = TestCaseGenerator(api_dir=str(api_dir), output_dir=str(output_dir), base_urls=[])
    generated_files = asyncio.run(generator.generate_parametrized_list_testcases(str(har_file), "test_task"))

    # 应该成功生成，而不是因为无参数被跳过
    assert len(generated_files) == 1
    filepath = generated_files[0]
    assert os.path.exists(filepath)

    # 验证生成的是场景测试，不是参数化测试
    content = Path(filepath).read_text(encoding="utf-8")

    # 场景测试不含pytest.mark.parametrize，包含步骤函数
    assert "pytest.mark.parametrize" not in content
    assert "step_" in content
    assert "common_DemoProduct" in content


@allure.feature("测试用例生成器")
@allure.story("批量生成测试用例")
@allure.title("测试描述含排除关键字时不使用参数化列表模式")
def test_generate_batch_list_query_exclude_keywords(tmp_path, write_har, monkeypatch):
    # HAR：/api/order/list 和 /api/order/detail 各两条不同参数的请求
    har_file = write_har([
        _make_har_entry("https://example.com/api/order/list", query_string=[{"name": "status", "value": "1"}]),
        _make_har_entry("https://example.com/api/order/list", query_string=[{"name": "status", "value": "2"}]),
        _make_har_entry("https://example.com/api/order/detail", query_string=[{"name": "id", "value": "100"}]),
        _make_har_entry("https://example.com/api/order/detail", query_string=[{"name": "id", "value": "200"}]),
    ])

    api_dir = tmp_path / "apis"
    api_dir.mkdir(parents=True)
    # 描述命中“查询”且不含排除关键字 → 应参数化
    (api_dir / "order_list.py").write_text(
        '''
data = {"status": 1}

def order_list(data=data):
    """
    查询订单列表
    /api/order/list
    """
    url = "/api/order/list"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "order_list.py",
        url="/api/order/list",
        description="查询订单列表",
        data={"status": 1},
        har_param_values={"status": ["1", "2"]},
    )
    # 描述同时命中“查询”和排除关键字“详情” → 应使用场景模式
    (api_dir / "order_detail.py").write_text(
        '''
data = {"id": 100}

def order_detail(data=data):
    """
    查询订单详情
    /api/order/detail
    """
    url = "/api/order/detail"
    return client.get(url=url, params=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(
        api_dir / "order_detail.py",
        url="/api/order/detail",
        description="查询订单详情",
        data={"id": 100},
    )

    # 覆盖配置：列表关键字 + 排除关键字
    APIConfig.get_config("LIST_QUERY_KEYWORDS")
    config = APIConfig._config
    assert config is not None
    monkeypatch.setitem(config, "LIST_QUERY_KEYWORDS", ["列表", "查询"])
    monkeypatch.setitem(config, "LIST_QUERY_EXCLUDE_KEYWORDS", ["详情"])

    output_dir = tmp_path / "output"
    generator = TestCaseGenerator(
        api_dir=str(api_dir), output_dir=str(output_dir), base_urls=["https://example.com"]
    )
    result = asyncio.run(
        generator.generate_batch_testcases(
            [str(api_dir)], task_id="test_task", overwrite=True, har_file_path=str(har_file)
        )
    )
    assert result["generated"] == 2

    contents = {}
    for fp in result["generated_files"]:
        contents[os.path.basename(fp)] = Path(fp).read_text(encoding="utf-8")

    # 对照组：无排除关键字 → 参数化模式
    assert "pytest.mark.parametrize" in contents["test_order_list.py"]
    # 实验组：含“详情”排除关键字 → 场景模式（无参数化，含步骤函数）
    detail_content = contents["test_order_detail.py"]
    assert "pytest.mark.parametrize" not in detail_content
    assert "step_" in detail_content


# ==================== 异步 / 同步模式测试 ====================


@allure.feature("测试用例生成器")
@allure.story("异步模式")
@allure.title("测试 async/sync 模式生成测试方法定义")
@pytest.mark.parametrize("async_mode,expected", [
    (True, "async def test_user_login(self):"),
    (False, "def test_user_login(self):"),
])
def test_scenario_test_method_definition_mode(async_mode, expected, tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)
    (api_dir / "user_login.py").write_text(
        '''
def user_login(data=data):
    """
    test
    /api/login
    """
    url = "/api/login"
    return client.post(url=url, json=data)
''',
        encoding="utf-8",
    )
    _write_api_sidecar(api_dir / "user_login.py", url="/api/login", description="test")

    render_ctx = build_render_ctx(async_mode, str(api_dir))
    result = gen_scenario_test_method_definition(
        render_ctx, str(api_dir / "user_login.py")
    )
    content = "\n".join(result)
    assert expected in content
    if not async_mode:
        assert "async def" not in content


@allure.feature("测试用例生成器")
@allure.story("异步模式")
@allure.title("测试 async/sync 模式步骤函数体")
@pytest.mark.parametrize("async_mode,expected_keyword,unexpected_keyword", [
    (True, "async with", None),
    (False, "with", "async with"),
])
def test_step_function_body_mode(async_mode, expected_keyword, unexpected_keyword):
    render_ctx = build_render_ctx(async_mode, "apis")
    api_info = APIFileInfo()
    api_info.data = {"name": ""}  # 声明 data 渠道，触发 data=data 渲染分支
    content = []
    gen_step_function_body(
        render_ctx, content, "user_login", api_info,
        ParsedRequestInfo(query_params={}, post_data={"name": "test"})
    )
    result = "\n".join(content)
    assert f"{expected_keyword} user_login(data=data, headers=self.headers) as r:" in result
    if unexpected_keyword:
        assert unexpected_keyword not in result


@allure.feature("测试用例生成器")
@allure.story("异步模式")
@allure.title("测试 async/sync 模式导入语句")
@pytest.mark.parametrize("async_mode,should_contain,should_not_contain", [
    (True, "from har2pytest.client import client, async_client", None),
    (False, None, "client.set_client"),
])
def test_imports_mode(async_mode, should_contain, should_not_contain):
    render_ctx = build_render_ctx(async_mode, "apis")
    result = gen_test_case_imports(
        render_ctx, service_package="test_service", function_name="test_api"
    )
    content = "\n".join(result)
    if should_contain:
        assert should_contain in content
        assert "client.set_client(async_client)" in content
    if should_not_contain:
        assert should_not_contain not in content


# ==================== 数据库参数消费测试 ====================


@pytest.mark.parametrize("params,data,db_params,expected_query,expected_post", [
    # 同名键被示例值覆盖，未匹配的 DB 字段不新增，其余参数保持原值
    pytest.param(
        {"id": "", "pageNum": 1},
        {"id": "", "demoVisitRemark": ""},
        {"table": "demo_db.demo_table", "values": {
            "id": {"value": 9001, "remark": "示例值"},
            "demoVisitRemark": {"value": "顾客已回访", "remark": "示例值"},
            "dbOnlyField": {"value": 1, "remark": "示例值"},
        }},
        {"id": 9001, "pageNum": 1},
        {"id": 9001, "demoVisitRemark": "顾客已回访"},
        id="仅覆盖同名键且不新增参数",
    ),
    # 非 id 类空值参数保持原样（id 类兜底由专门用例覆盖）
    pytest.param(
        {"demoVisitRemark": ""},
        {"demoVisitRemark": ""},
        None,
        {"demoVisitRemark": ""},
        {"demoVisitRemark": ""},
        id="无db_params时原样返回",
    ),
    # None（数值声明）兜底为 int 1，空串（字符串声明）兜底为 "1"，保持声明类型形态；
    # paid 仅因拼写结尾含 id 不算 id 类，name 非 id 类空值不动
    pytest.param(
        {"id": None, "row_id": None, "materialId": "", "paid": None, "name": ""},
        {"id": ""},
        None,
        {"id": 1, "row_id": 1, "materialId": "1", "paid": None, "name": ""},
        {"id": "1"},
        id="id类参数无值时兜底为首条主键",
    ),
    pytest.param(
        {"id": None},
        {},
        {"table": "demo_db.demo_table", "values": {"id": {"value": 9001, "remark": "示例值"}}},
        {"id": 9001},
        {},
        id="db_params已给id示例值时不被兜底覆盖",
    ),
])
@allure.feature("测试用例生成器")
@allure.story("数据库参数消费")
@allure.title("测试 _apply_db_example_values 各形态")
def test_apply_db_example_values_forms(params, data, db_params, expected_query, expected_post):
    api_info = APIFileInfo()
    api_info.params = params
    api_info.data = data
    if db_params is not None:
        api_info.db_params = db_params

    query_params, post_data = _apply_db_example_values(api_info)

    assert query_params == expected_query
    assert post_data == expected_post


@allure.feature("测试用例生成器")
@allure.story("生成测试用例内容")
@allure.title("无 HAR 且库探测未命中时 id 兜底渲染进用例参数")
def test_generate_scenario_fallback_id_when_db_probe_misses(tmp_path):
    api_dir = tmp_path / "apis" / "test_service"
    api_dir.mkdir(parents=True)

    api_file = api_dir / "demo_save_download_log.py"
    api_file.write_text(
        '''
headers = {
    "GW-Client": "test",
}
def demo_save_download_log(data=None, headers=headers):
    """
    保存下载日志
    /api/demo/saveDownloadLog
    """
    url = "/api/demo/saveDownloadLog"
    return client.post(url=url, headers=headers, json=data)
''',
        encoding="utf-8",
    )

    # 无 HAR 且无 db_params：模拟请求的 id 空值走兜底，channel 属非 id 类保持原样
    _write_api_sidecar(
        api_file,
        url="/api/demo/saveDownloadLog",
        description="保存下载日志",
        data={"channel": None, "id": None},
    )

    generator = TestCaseGenerator(api_dir=str(api_dir))
    content = generator.generate_scenario_test_content(
        har_file_path=None,
        api_files=[str(api_file)],
        task_id=None,
        target_api_file=str(api_file),
    )

    assert content is not None
    # 兜底后的 id 不再是空值，按既有规则进入用例级 test_data 集中管理（引用为单引号形态）
    assert "'id': 1," in content
    assert "\"id\": test_data['id']," in content
    # 非 id 类的空值参数仍按字面量输出
    assert '"channel": None,' in content
