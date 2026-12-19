import asyncio
import copy
import datetime
import os
import pathlib
import time
from pathlib import Path
import sys
parent_path = Path(__file__).parent.parent 
#sys.path.insert(0, str(parent_path))
from pathlib import Path
from fastapi import HTTPException, UploadFile
from fastapi.responses import JSONResponse
from format.formatTransform import format
from utils.client import *
from layout.mineru_call import mineru_layout
from titles.title_process import title_process
from images_tables.image.image_info import *
from images_tables.table.table_info import *
from utils.rm_equations import *
from minioStore.store import store_images
from minioStore.changePath import changeImagesPath
from utils.client import create_client, create_async_client, get_model_name
import json
from  utils.get_index_list import get_page_index_list
from red_title.redtitle import red_title_process
from utils.jsonchangefunction import convert_json_format
from images_tables.processing_policy import MAX_LLM_ASSET_COUNT, should_skip_llm_processing
import ast
AVALIABLE_FORMATS = ["pdf", "docx", "doc", "wps", "odt", "pptx", "ppt", "ofd", "md", "ceb", "jpg", "jpeg", "png", "txt", "xlsx"]
def py_dict_to_json_var(py_dict_str):
    """
    将 Python 字典字符串转换为合法的 JSON 对象（变量）
    
    输入: Python 字典格式的字符串（单引号）
    输出: JSON 对象（Python 中的 dict/list 等）
    """
    # 先用 ast.literal_eval 解析 Python 字面量
    python_obj = ast.literal_eval(py_dict_str)
    
    # 通过 json.dumps 再 json.loads 确保转换为标准 JSON 对象
    # 这样可以处理 Python 特有的数据类型（如 tuple、set 等）
    json_str = json.dumps(python_obj)
    json_obj = json.loads(json_str)
    
    return json_obj
async def interface1_json(save_filepath,vlm_enable,red_title_enable,image_class,image_desc,image_html,table_kv,table_desc,table_html,cfg,request_id,progress_callback=None):

    total_started_at = time.perf_counter()
    stage_timings = []
    active_stage_name = None
    active_stage_started_at = None

    def record_stage(stage_name, started_at):
        nonlocal active_stage_name, active_stage_started_at
        elapsed = time.perf_counter() - started_at
        stage_timings.append((stage_name, elapsed))
        print(f"[阶段完成] {stage_name}: {elapsed:.3f}s")
        active_stage_name = None
        active_stage_started_at = None

    def start_stage(stage_name):
        nonlocal active_stage_name, active_stage_started_at
        active_stage_name = stage_name
        active_stage_started_at = time.perf_counter()
        print(f"[阶段开始] {stage_name}")
        return active_stage_started_at

    def print_execution_summary():
        print("\n" + "=" * 72)
        print("完整执行日志汇总")
        print("=" * 72)
        for stage_name, elapsed in stage_timings:
            print(f"[阶段耗时] {stage_name}: {elapsed:.3f}s")
        print(f"[阶段耗时] 总耗时: {time.perf_counter() - total_started_at:.3f}s")
        print("=" * 72)

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

    output_path = Path(cfg['output_path']).resolve() 
    output_path_temp = Path(cfg['output_path_temp']).resolve()
    folder_name=f"{timestamp}_{Path(save_filepath).stem}"

    print(f"接口1核心逻辑参数: vlm_enable={vlm_enable}, red_title_enable={red_title_enable}, image_class={image_class}, image_desc={image_desc}, image_html={image_html}, table_kv={table_kv}, table_desc={table_desc}, table_html={table_html}")
    client_started_at = time.perf_counter()
    print("创建大模型客户端...")
    title_client = create_client(cfg['title_model'])
    #image_client = create_client(cfg['image_model']['BASE_URL'], cfg['image_model']['API_KEY'], cfg['image_model']['connection_timeout'], cfg['image_model']['process_timeout'])
    image_client = create_async_client(
        config=cfg['image_model'],
        max_connections=cfg['image_process_nums'],
        require_multimodal=True,
    )

    table_client = create_async_client(
        config=cfg['table_model'],
        max_connections=cfg['table_process_nums'],
    )
    #table_client = create_client(cfg['table_model']['BASE_URL'], cfg['table_model']['API_KEY'], cfg['table_model']['connection_timeout'], cfg['table_model']['process_timeout'])
    red_title_client = create_client(cfg['red_title_model'], require_multimodal=True)
    print("大模型客户端创建完成")
    record_stage("大模型客户端初始化", client_started_at)
    """
    #将上传文件保存到本地
    try:
        file_name = file.filename
        save_path = "../data/doc"
        if not os.path.exists(save_path):
            os.makedirs(save_path)
        save_filepath = os.path.join(save_path, file_name)
        with open(save_filepath, "wb") as f:
            f.write(file.file.read())
    except AttributeError:
        return JSONResponse(content={"error": "文件上传出错"})
    """
    status_code = 200
    status_message = "SUCCESS"
    title_error_msg = ""
    image_error_msg = ""
    table_error_msg = ""
    red_title_error_msg = ""
    image_count = 0
    table_count = 0
    timed_out = False
    timeout_reason = "处理超时"
    timeout_seconds = cfg.get('task_timeout_seconds', 300)
    deadline = total_started_at + timeout_seconds

    def remaining():
        return deadline - time.perf_counter()

    async def post_mineru_stages():
        """MinerU 之后的全部加工阶段。

        同步的标题/红头/图片上传调用放进线程，总截止时间到达时
        asyncio.wait_for 才能取消它们并降级返回 MinerU 结果。
        """
        nonlocal json_data, title_error_msg, image_error_msg, table_error_msg
        nonlocal red_title_error_msg, image_count, table_count

        title_started_at = start_stage("标题层级处理")
        try:
            json_data, title_error_msg = await asyncio.to_thread(
                title_process,  # 大模型client
                client=title_client,
                model=get_model_name(cfg['title_model']),  # 大模型model name
                json_data=json_data,  # json数据，避免io
                output_path=str(output_path),
                file_name=file_name,
                folder_name=folder_name,
                vlm_enable=vlm_enable,
                image_inputs=None,
                pdf_path=save_filepath if cfg['title_process']['extract_mode'] in {'multimodal_only'} else None,
                extract_mode=cfg['title_process']['extract_mode'],
                precision_profile=cfg['title_process']['precision_profile'],
            )
        except Exception as e:
            title_error_msg = str(e)
            print(f"[标题层级处理] 大模型调用失败，保留原始内容继续: {e}")
        record_stage("标题层级处理", title_started_at)

        image_started_at = start_stage("图片处理")
        try:
            json_data, image_error_msg, image_count = await add_image_info(json_data, vlm_enable, image_client, get_model_name(cfg['image_model']), output_path, folder_name, image_class, image_desc, image_html, skip_asset_llm)
        except Exception as e:
            image_error_msg = str(e)
            print(f"[图片处理] 大模型调用失败，保留原始内容继续: {e}")
        record_stage(f"图片处理（{image_count}张）", image_started_at)

        table_started_at = start_stage("表格处理")
        try:
            json_data, table_error_msg, table_count = await add_table_info(json_data, vlm_enable, table_client, get_model_name(cfg['table_model']), output_path, folder_name, table_kv, table_desc, table_html, skip_asset_llm)
        except Exception as e:
            table_error_msg = str(e)
            print(f"[表格处理] 大模型调用失败，保留原始内容继续: {e}")
        record_stage(f"表格处理（{table_count}张）", table_started_at)

        #上传图片到minio
        asset_started_at = start_stage("图片表格资源上传及路径处理")
        remove_equations(json_data, output_path, folder_name, vlm_enable)
        images_path = output_path / folder_name / ('vlm' if vlm_enable else 'auto') / 'images'
        await asyncio.to_thread(
            store_images, images_path, file_name, timestamp,
            cfg['MinIO']['IP'], cfg['MinIO']['ACCESS_KEY'],
            cfg['MinIO']['SECRET_KEY'], cfg['MinIO']['BUCKET_NAME'])
        json_data = changeImagesPath(json_data, output_path, folder_name, vlm_enable, cfg, timestamp, file_name)
        with open('../test.json', 'w', encoding='utf-8') as f:
            json.dump(json_data, f, ensure_ascii=False, indent=4)
        record_stage("图片表格资源上传及路径处理", asset_started_at)
        #红头文件处理
        images_output_path = output_path / folder_name / ('vlm' if vlm_enable else 'auto') / "page_images"
        images_output_path.mkdir(parents=True, exist_ok=True)

        if red_title_enable:
            red_title_started_at = start_stage("红头文件信息处理")
            #红头文件信息提取
            #返回加入红头文件信息的json和红头处理的错误信息，如果没有错误则为空字符串
            try:
                to_delete_page_index_list = get_page_index_list(json_data)
                result = await asyncio.to_thread(
                    red_title_process,
                    save_filepath,  # pdf文件路径
                    images_output_path,  # pdf转图片的保存路径
                    json_data,  # 待处理的完整json数据
                    red_title_client,  # 已创建好的大模型client
                    get_model_name(cfg['red_title_model']),  # 大模型model name
                    delete_pages=to_delete_page_index_list)
                json_data = result.get("modified_json") or json_data  # 失败时为 None，必须回退到原 JSON
                red_title_error_msg = result.get("error") or ""
            except Exception as e:
                red_title_error_msg = str(e)
                print(f"[红头文件信息处理] 大模型调用失败，保留原始内容继续: {e}")
            record_stage("红头文件信息处理", red_title_started_at)
        else:
            print("[阶段跳过] 红头文件信息处理：未启用")
        #将json格式转换为甲方指定格式
        format_started_at = start_stage("结果格式转换")
        json_data = convert_json_format(json_data)
        record_stage("结果格式转换", format_started_at)

    try:
        #将文件转为pdf格式
        conversion_started_at = start_stage("文件格式转换")
        file_format = Path(save_filepath).suffix[1:]
        print(f"上传文件格式: {file_format}")
        file_name = Path(save_filepath).stem
        print(f"上传文件名: {file_name}")
        folder_name=f"{timestamp}_{file_name}"
        print(f"生成的文件夹名: {folder_name}")
        if file_format in AVALIABLE_FORMATS:
            if file_format != "pdf":
                save_filepath = format(save_filepath)
        else:
            raise HTTPException(status_code=400, detail=f"不支持的文件格式：{file_format}")
        print(f"文件已保存并转换为PDF格式，路径: {save_filepath}")
        record_stage("文件格式转换", conversion_started_at)
        #调用mineru服务进行布局分析，获取json数据
        mineru_started_at = start_stage("MinerU布局分析")
        print("调用mineru服务进行布局分析...")
        json_data = await mineru_layout(save_filepath,output_path,request_id,output_path_temp,folder_name,vlm_enable,file_name)
        print("mineru服务调用完成，开始后续处理...")
        record_stage("MinerU布局分析", mineru_started_at)
        if progress_callback:
            print("调用回调函数，返回mineru阶段数据...")
            await progress_callback(
                stage="mineru",
                data=json_data
            )
        skip_asset_llm = should_skip_llm_processing(json_data)
        if skip_asset_llm:
            print(f"MinerU 输出中的图片和表格总数超过 {MAX_LLM_ASSET_COUNT}，跳过图片和表格大模型处理。")
        # 超时兜底：MinerU 解析结果 + 格式转换。后续阶段超时都返回这份快照。
        fallback_partitions = convert_json_format(copy.deepcopy(json_data))

        try:
            if remaining() <= 0:
                raise asyncio.TimeoutError
            await asyncio.wait_for(post_mineru_stages(), timeout=remaining())
        except asyncio.TimeoutError:
            timed_out = True
            json_data = fallback_partitions
            timeout_stage = active_stage_name
            if timeout_stage in ("图片处理", "表格处理"):
                timeout_reason = "文件图表过多"
            elif timeout_stage in ("标题层级处理", "红头文件信息处理"):
                timeout_reason = "文件太大"
            else:
                timeout_reason = "处理超时"
            if active_stage_name and active_stage_started_at:
                stage_timings.append((
                    f"{active_stage_name}（超时中止）",
                    time.perf_counter() - active_stage_started_at,
                ))
                active_stage_name = None
                active_stage_started_at = None
            print(
                f"[超时] 处理超过 {timeout_seconds}s（阶段: {timeout_stage or '无'}），"
                f"{timeout_reason}，返回 MinerU 解析结果"
            )


    except FileNotFoundError as e:
        status_code = 404
        status_message = f"FILE_NOT_FOUND: {str(e)}"
    
    except PermissionError as e:
        status_code = 403
        status_message = f"PERMISSION_DENIED: {str(e)}"
    except ValueError as e:
        status_code = 400
        status_message = f"BAD_REQUEST: {str(e)}"
    except Exception as e:
        status_code = 500
        status_message = f"INTERNAL_ERROR: {str(e)}"

    if active_stage_name and active_stage_started_at:
        failed_elapsed = time.perf_counter() - active_stage_started_at
        failed_stage = f"{active_stage_name}（失败: {status_message}）"
        stage_timings.append((failed_stage, failed_elapsed))
        print(f"[阶段失败] {active_stage_name}: {failed_elapsed:.3f}s，{status_message}")
        active_stage_name = None
        active_stage_started_at = None
    # shortcut: 超时后标题/红头线程可能仍在后台使用同步 client，不主动 close，随请求对象回收
    if not timed_out:
        title_client.close()
        red_title_client.close()
    await image_client.close()
    await table_client.close()


    extra_errors = []
    if image_error_msg:
        extra_errors.append(f"图片提取异常: {image_error_msg}")
    if table_error_msg:
        extra_errors.append(f"表格提取异常: {table_error_msg}")
    if red_title_error_msg:
        extra_errors.append(f"红头处理异常: {red_title_error_msg}")
    if title_error_msg:
        extra_errors.append(f"标题层级分析异常: {title_error_msg}")
    if extra_errors:
        print(f"[降级] 大模型阶段出错: {' | '.join(extra_errors)}")

    if status_code == 200 and timed_out:
        # 对外不暴露超时阈值；按超时阶段区分：只有图表处理超时才提示文件图表过多
        status_message = f"PARTIAL_SUCCESS: {timeout_reason}，返回 MinerU 解析结果"
        if extra_errors:
            status_message += "；大模型调用失败: " + " | ".join(extra_errors)
    elif status_code == 200 and extra_errors:
        status_message = "PARTIAL_SUCCESS: 大模型调用失败，结果已按原格式返回: " + " | ".join(extra_errors)
    return_json={
        "status_code": status_code,
        "status_message": status_message,
        "partitions": json_data if status_code == 200 else []
    }
    if progress_callback:
        print("调用回调函数，返回最终数据...")
        await progress_callback(
            stage="final",
            data=return_json
        )
    print_execution_summary()
    return return_json,folder_name
