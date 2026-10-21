"""Policies for limiting expensive image and table LLM processing."""

MAX_LLM_ASSET_COUNT = 10


def count_image_table_blocks(json_data):
    """Count MinerU image and table blocks in the parsed document."""
    blocks = json_data.get("output", [])
    image_count = sum(block.get("type") == "image" for block in blocks)
    table_count = sum(block.get("type") == "table" for block in blocks)
    return image_count, table_count


def should_skip_llm_processing(json_data):
    image_count, table_count = count_image_table_blocks(json_data)
    return image_count + table_count > MAX_LLM_ASSET_COUNT
