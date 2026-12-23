"""
创建日期：2026-11-23
文件功能：兼容旧调用方导入的默认提示词常量，运行时由配置选版。
"""

from meta_agent.prompts.registry import load_template

SYSTEM_PROMPT = load_template("patient").text
CLINICIAN_SYSTEM_PROMPT = load_template("clinician").text
STUDENT_SYSTEM_PROMPT = load_template("student").text
OPERATOR_SYSTEM_PROMPT = load_template("operator").text
