import time
import traceback
from collections.abc import Generator

import bpy

from ..util import log

# Long jobs are generators yielding (fraction done, text); a modal operator runs them in slices so the UI can redraw.

SLICE_SECONDS = 0.2

state = {"factor": 0.0, "text": ""}


def run_to_end(steps: Generator):
    while True:
        try:
            next(steps)
        except StopIteration as stop:
            return stop.value


# Maps a step generator's progress onto start..end.
def scaled(steps: Generator, start: float, end: float):
    while True:
        try:
            factor, text = next(steps)
        except StopIteration as stop:
            return stop.value
        yield start + factor * (end - start), text


def draw_status(self, context) -> None:
    layout = self.layout
    # A spacer on each side centres the bar.
    layout.separator_spacer()
    row = layout.row()
    row.ui_units_x = 20
    row.progress(factor=state["factor"], text=f"{state['text']} ({state['factor']:.0%})")
    layout.separator_spacer()
    layout.label(text="Esc to cancel")


# Mix into an operator and return run_steps(...) from execute.
class ProgressOperator:
    def run_steps(self, context, steps: Generator, on_finished=None) -> set:
        self._on_finished = on_finished
        self.cancelled = False
        if bpy.app.background:
            run_to_end(steps)
            if on_finished:
                on_finished(context)
            return {'FINISHED'}
        self._steps = steps
        # Timer events lack the operator's area, which bpy.ops calls may need.
        self._override = {"window": context.window, "area": context.area, "region": context.region}
        self._start = time.perf_counter()
        # The status bar is a global area that tag_redraw can't reach; status_text_set redraws it.
        self._workspace = context.workspace
        state.update(factor=0.0, text=self.bl_label)
        self._workspace.status_text_set(draw_status)
        self._timer = context.window_manager.event_timer_add(0.01, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC':
            self.cancelled = True
            self._steps.close()
            self.report({'WARNING'}, f"{self.bl_label} cancelled")
            return self._finish(context)
        if event.type != 'TIMER':
            # Swallow input so the scene can't be edited mid-job.
            return {'RUNNING_MODAL'}

        deadline = time.perf_counter() + SLICE_SECONDS
        try:
            with context.temp_override(**self._override):
                while time.perf_counter() < deadline:
                    state["factor"], state["text"] = next(self._steps)
        except StopIteration:
            return self._finish(context)
        except Exception as e:
            self.report({'ERROR'}, f"{self.bl_label} failed: {e}")
            return self._finish(context, error=e)
        self._workspace.status_text_set(draw_status)
        return {'RUNNING_MODAL'}

    def _finish(self, context, error: Exception | None = None) -> set:
        context.window_manager.event_timer_remove(self._timer)
        self._workspace.status_text_set(None)
        if error is not None:
            traceback.print_exception(error)
        log.i(f"{self.bl_label} took {time.perf_counter() - self._start:.1f}s")
        if self._on_finished:
            self._on_finished(context)
        # FINISHED even on Esc or error, so partial work is one undo step.
        return {'FINISHED'}
