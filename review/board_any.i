// Expose the type expected by pcbnew's SWIG Serialize method.
%module board_any
%{
#include <google/protobuf/any.pb.h>
%}

namespace google {
namespace protobuf {
    class Any {
    public:
        Any();
        ~Any();
    };
}
}

%inline %{
PyObject* serialize(const google::protobuf::Any& item) {
    const std::string bytes = item.SerializeAsString();
    return PyBytes_FromStringAndSize(bytes.data(), bytes.size());
}
%}
