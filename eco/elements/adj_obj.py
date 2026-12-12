from eco.elements.detector import DetectorGet
from .assembly import Assembly

from .adjustable import AdjustableGetSet
from functools import partial


def _wait_for(changer):
    """Wait for the base dict's write. A setter built with
    ``set_returns_changer=True`` that waits itself (or has nothing to change)
    returns None instead of a Changer: the write is already done then."""
    if changer is not None:
        changer.wait()


class AdjustableObject(Assembly):
    def __init__(self, adjustable_dict, is_setting_children=False, name=None):
        super().__init__(name=name)
        self._append(adjustable_dict, name="_base_dict", is_setting=False)
        self.init_object(is_setting_children=is_setting_children)

    def set_field(self, fieldname, value):
        # set_target_value(..., hold=False) (AdjustableGetSet's default)
        # starts its Changer's background thread immediately and returns --
        # .wait() here is required, not optional: a caller doing
        # `some_field.set_target_value(x).wait()` on the per-field
        # AdjustableGetSet this feeds (see init_object below) only joins
        # *that* Changer's thread, which just calls this method and returns;
        # without waiting here too, the real underlying write above keeps
        # running orphaned after the caller believes it's done, and a
        # second set_field() call racing it can read a get_current_value()
        # that doesn't yet reflect it, silently clobbering it.
        d = self._base_dict.get_current_value()
        if fieldname not in d.keys():
            raise Exception(f"{fieldname} is not in dictionary")
        d[fieldname] = value
        _wait_for(self._base_dict.set_target_value(d))

    def get_field(self, fieldname):
        d = self._base_dict.get_current_value()
        if fieldname not in d.keys():
            raise Exception(f"{fieldname} is not in dictionary")
        return d[fieldname]

    def update_base_dict(self, updatedict):
        tmp = self._base_dict.get_current_value()
        tmp.update(updatedict)
        _wait_for(self._base_dict.set_target_value(tmp))  # see set_field's comment
        self.__init__(self._base_dict, name=self.name)

    def init_object(self, is_setting_children=False):
        # super().__init__(name=self.name)
        for k, v in self._base_dict.get_current_value().items():
            tadj = AdjustableGetSet(
                partial(self.get_field, k), partial(self.set_field, k), name=k
            )
            if k in self.__dict__.keys():
                ln = f"{k}_"
            else:
                ln = f"{k}"
            if type(v) is dict:

                self._append(
                    AdjustableObject(tadj, name=k),
                    call_obj=False,
                    is_setting=is_setting_children,
                    name=ln,
                    is_display="recursive",
                )
            else:
                self._append(
                    tadj,
                    call_obj=False,
                    is_setting=is_setting_children,
                    is_display=True,
                    name=ln,
                )


class DetectorObject(Assembly):
    def __init__(self, detector_dict, name=None):
        super().__init__(name=name)
        self._base_dict = detector_dict
        self.init_object()

    def get_field(self, fieldname):
        d = self._base_dict.get_current_value()
        if fieldname not in d.keys():
            raise Exception(f"{fieldname} is not in dictionary")
        return d[fieldname]

    def init_object(self):
        # super().__init__(name=self.name)
        for k, v in self._base_dict.get_current_value().items():
            tdet = DetectorGet(partial(self.get_field, k), name=k)
            if k in self.__dict__.keys():
                ln = f"{k}_"
            else:
                ln = f"{k}"
            if type(v) is dict:

                self._append(
                    DetectorObject(tdet, name=k),
                    call_obj=False,
                    is_setting=False,
                    name=ln,
                    is_display="recursive",
                )
            else:
                self._append(
                    tdet, call_obj=False, is_setting=False, is_display=True, name=ln
                )
