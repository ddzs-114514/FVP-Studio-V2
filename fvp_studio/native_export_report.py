"""Lossless, file-local references for repeated diagnostics in a native export."""
import json


def _same(left, right):
    # JSON booleans and numbers compare equal in Python. Keep their types.
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(v, right[k]) for k, v in left.items())
    if isinstance(left, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    return left == right


def _stack_report(stack, path):
    functions = {}
    for entry, function in stack['functions'].items():
        rows = function.get('specializations', [])
        if len(rows) < 2:
            functions[entry] = function
            continue
        seen = {}
        compact = []
        for index, row in enumerate(rows):
            conditions = row.get('constant_conditions')
            if conditions:
                key = json.dumps(conditions, separators=(',', ':'), sort_keys=True, allow_nan=False)
                if key in seen:
                    ref = f'{path}/functions/{entry}/specializations/{seen[key]}/constant_conditions'
                    if len(key) > len(ref) + 12:
                        row = dict(row, constant_conditions={'$ref': ref})
                else:
                    seen[key] = index
            compact.append(row)
        functions[entry] = dict(function, specializations=compact)
    return dict(stack, functions=functions)


def _thread_report(image, path):
    result = dict(image)
    for name, section in image.items():
        if not isinstance(section, dict):
            continue
        # Each binding may include a full copy of its prerequisite binding.
        for key, child in section.items():
            if isinstance(key, str) and key.startswith('native_') and isinstance(child, dict) and _same(child, image.get(key)):
                if result[name] is section:
                    result[name] = dict(section)
                result[name][key] = {'$ref': f'{path}/{key}'}
    stack = result.get('native_stack_usage')
    if isinstance(stack, dict) and isinstance(stack.get('functions'), dict):
        result['native_stack_usage'] = _stack_report(stack, path + '/native_stack_usage')
    return result


def write_native_report(report, stream):
    """Keep the full in-memory report for existing installer and compiler callers."""
    saved = dict(report)
    for name, owner, field in (
        ('native_scene_thread_image', 'native_scene_state', 'native_thread_image'),
        ('native_cg_thread_image', 'native_cg', 'private_scene_thread_image'),
    ):
        image = report.get(name)
        if not isinstance(image, dict):
            continue
        path = '#/' + name
        saved[name] = _thread_report(image, path)
        wrapper = report.get(owner)
        if isinstance(wrapper, dict) and _same(wrapper.get(field), image):
            saved[owner] = {**wrapper, field: {'$ref': path}}
        saved['report_storage'] = 'fvp-native-report/local-json-pointer-v1'
    # Join encoder chunks before writing. Each top-level field stays on its own
    # line, including the ordinary ED events, warnings and file identities.
    stream.write('{')
    for index, (key, value) in enumerate(saved.items()):
        stream.write(',\n' if index else '\n')
        stream.write(json.dumps(key) + ':')
        stream.write(json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False))
    stream.write('\n}')
